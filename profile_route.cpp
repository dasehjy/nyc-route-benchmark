// Standalone diagnostic driver. The timed benchmark builds route_bench.cpp directly.
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wreturn-type"  // The included main relies on its implicit return.
#define main formal_benchmark_main
#include "route_bench.cpp"
#undef main
#pragma GCC diagnostic pop

#define WIN32_LEAN_AND_MEAN
#include <windows.h>

#include <atomic>
#include <cmath>
#include <iomanip>
#include <map>
#include <thread>

class Handle {
public:
    explicit Handle(HANDLE handle) : value(handle) {
        if (!value) throw std::runtime_error("Windows handle creation failed: " + std::to_string(GetLastError()));
    }
    ~Handle() { CloseHandle(value); }
    Handle(const Handle&) = delete;
    Handle& operator=(const Handle&) = delete;
    HANDLE get() const { return value; }

private:
    HANDLE value;
};

struct StackSample {
    std::array<DWORD64, 48> pcs{};
    std::size_t frames = 0;
};

StackSample capture(HANDLE worker, ULONG_PTR low, ULONG_PTR high) {
    StackSample sample;
    CONTEXT context{};
    context.ContextFlags = CONTEXT_FULL;
    if (!GetThreadContext(worker, &context)) return sample;
    while (context.Rip && context.Rsp >= low && context.Rsp <= high - sizeof(DWORD64)) {
        const bool is_leaf = sample.frames == 0;
        sample.pcs[sample.frames++] = context.Rip - (is_leaf ? 0 : 1);
        if (sample.frames == sample.pcs.size()) break;
        const auto previous = context.Rsp;
        DWORD64 image_base = 0;
        if (auto* entry = RtlLookupFunctionEntry(context.Rip, &image_base, nullptr)) {
            PVOID handler_data = nullptr;
            DWORD64 frame = 0;
            RtlVirtualUnwind(UNW_FLAG_NHANDLER, image_base, context.Rip, entry,
                             &context, &handler_data, &frame, nullptr);
        } else {
            // A Win64 leaf with no unwind entry keeps the return address at RSP.
            context.Rip = *reinterpret_cast<const DWORD64*>(context.Rsp);
            context.Rsp += sizeof(DWORD64);
        }
        if (context.Rsp <= previous) break;
    }
    return sample;
}

std::uint64_t thread_time(HANDLE worker) {
    FILETIME creation{}, exit{}, kernel{}, user{};
    if (!GetThreadTimes(worker, &creation, &exit, &kernel, &user)) {
        throw std::runtime_error("GetThreadTimes failed");
    }
    const auto ticks = [](FILETIME time) {
        return (static_cast<std::uint64_t>(time.dwHighDateTime) << 32) | time.dwLowDateTime;
    };
    return ticks(kernel) + ticks(user);
}

[[gnu::noinline]] Answer profile_query(const Variants& graph, char group, const PlannedQuery& row) {
    return graph.query(group, row.from, row.to);
}

void print_stacks(const std::vector<StackSample>& samples) {
    const auto executable = GetModuleHandleW(nullptr);
    std::map<DWORD64, std::string> names;
    for (const auto& sample : samples) {
        for (std::size_t i = 0; i < sample.frames; ++i) {
            PVOID base = nullptr;
            const auto pc = sample.pcs[i];
            RtlPcToFileHeader(reinterpret_cast<PVOID>(pc), &base);
            const auto address = reinterpret_cast<DWORD64>(base);
            auto [name, inserted] = names.try_emplace(address);
            if (inserted) {
                char path[MAX_PATH]{};
                if (!base) name->second = "unknown";
                else if (base == executable) name->second = "exe";
                else if (GetModuleFileNameA(static_cast<HMODULE>(base), path, MAX_PATH)) {
                    name->second = path;
                    name->second.erase(0, name->second.find_last_of("/\\") + 1);
                } else name->second = "dll";
            }
            if (i) std::cout << ';';
            std::cout << name->second << '+' << std::hex << pc - address << std::dec;
        }
        std::cout << '\n';
    }
}

void profile(const char* graph_path, const char* plan_path, char group, double seconds, unsigned seed) {
    verify_fixture();
    auto input = read_graph(graph_path);
    const Variants graph(input);
    decltype(input.arcs){}.swap(input.arcs);
    const auto work = read_plan(plan_path, graph.nodes);
    for (const auto& row : work) {
        if (profile_query(graph, group, row).cost != row.expected) throw std::runtime_error("Warmup mismatch");
    }

    ULONG_PTR low = 0, high = 0;
    GetCurrentThreadStackLimits(&low, &high);
    const Handle worker(OpenThread(THREAD_GET_CONTEXT | THREAD_SUSPEND_RESUME | THREAD_QUERY_INFORMATION,
                                   FALSE, GetCurrentThreadId()));
    const Handle timer(CreateWaitableTimerExW(nullptr, nullptr, CREATE_WAITABLE_TIMER_HIGH_RESOLUTION,
                                              TIMER_MODIFY_STATE | SYNCHRONIZE));
    std::vector<StackSample> samples;
    samples.reserve(static_cast<std::size_t>(seconds * 600 + 1000));
    std::atomic<bool> running{true};
    bool timer_error = false;
    std::size_t failures = 0;
    auto suspended = Clock::duration::zero();
    const auto start_cpu = thread_time(worker.get());
    const auto start = Clock::now();
    std::thread sampler([&] {
        std::mt19937 random(seed);
        std::uniform_int_distribution<long> jitter(2000, 4000);
        while (running.load(std::memory_order_relaxed)) {
            LARGE_INTEGER due{};
            due.QuadPart = -10LL * jitter(random);
            if (!SetWaitableTimer(timer.get(), &due, 0, nullptr, nullptr, FALSE) ||
                WaitForSingleObject(timer.get(), INFINITE) != WAIT_OBJECT_0) {
                timer_error = true;
                break;
            }
            if (!running.load(std::memory_order_relaxed)) break;
            const auto before = Clock::now();
            if (SuspendThread(worker.get()) == DWORD(-1)) { ++failures; continue; }
            const auto sample = capture(worker.get(), low, high);
            if (ResumeThread(worker.get()) == DWORD(-1)) std::terminate();
            suspended += Clock::now() - before;
            if (sample.frames) samples.push_back(sample);
            else ++failures;
        }
    });

    std::size_t queries = 0;
    bool mismatch = false;
    try {
        do {
            for (const auto& row : work) {
                mismatch |= profile_query(graph, group, row).cost != row.expected;
                ++queries;
            }
        } while (!mismatch && std::chrono::duration<double>(Clock::now() - start).count() < seconds);
    } catch (...) {
        running.store(false, std::memory_order_relaxed);
        sampler.join();
        throw;
    }
    const auto elapsed = std::chrono::duration<double>(Clock::now() - start).count();
    running.store(false, std::memory_order_relaxed);
    sampler.join();
    const auto cpu = (thread_time(worker.get()) - start_cpu) / 10000000.0;
    if (timer_error || mismatch || samples.empty()) throw std::runtime_error("Profiling window failed");
    std::cout << std::setprecision(9) << queries << ',' << elapsed << ',' << cpu << ','
              << std::chrono::duration<double>(suspended).count() << ',' << failures << '\n';
    print_stacks(samples);
}

int main(int argc, char** argv) {
    try {
        if (argc != 6) throw std::runtime_error("Usage: route_profile GRAPH.gr PLAN.txt GROUP SECONDS SEED");
        const std::string group = argv[3];
        const auto seconds = std::stod(argv[4]);
        if (group.size() != 1 || std::find(groups.begin(), groups.end(), group[0]) == groups.end() ||
            !std::isfinite(seconds) || seconds < 0.1 || seconds > 120) {
            throw std::runtime_error("Invalid profiling group or duration");
        }
        profile(argv[1], argv[2], group[0], seconds, std::stoul(argv[5]));
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
