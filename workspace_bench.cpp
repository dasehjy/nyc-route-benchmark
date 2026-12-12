// Supplemental executable. Include the frozen solver for the fresh-state control.
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wreturn-type"
#define main frozen_benchmark_main
#include "route_bench.cpp"
#undef main
#pragma GCC diagnostic pop

#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <psapi.h>

#include <optional>

struct Workspace {
    explicit Workspace(Node nodes) : labels(nodes), stamps(nodes) {}

    std::vector<Distance> labels;
    std::vector<std::uint32_t> stamps;
    std::vector<QueueEntry> heap;
    std::uint32_t generation = 0;

    Distance label(Node node) const { return stamps[node] == generation ? labels[node] : infinity; }

    void begin(Node source) {
        if (++generation == 0) {
            std::fill(stamps.begin(), stamps.end(), 0);
            generation = 1;
        }
        heap.clear();
        improve(source, 0);
    }
    void pop() {
        std::pop_heap(heap.begin(), heap.end(), std::greater<>{});
        heap.pop_back();
    }
    void discard_stale() {
        while (!heap.empty() && heap.front().first != label(heap.front().second)) pop();
    }
    bool improve(Node node, Distance cost) {
        if (cost >= label(node)) return false;
        labels[node] = cost;
        stamps[node] = generation;
        heap.emplace_back(cost, node);
        std::push_heap(heap.begin(), heap.end(), std::greater<>{});
        return true;
    }
};

template<class Graph>
Answer reused_dijkstra(const Graph& graph, Workspace& state, Node source, Node target) {
    if (source == target) return {0, 0, 0};
    state.begin(source);
    Answer answer;
    for (;;) {
        state.discard_stale();
        if (state.heap.empty()) return answer;
        const auto [cost, u] = state.heap.front();
        state.pop();
        ++answer.settled;
        if (u == target) {
            answer.cost = cost;
            return answer;
        }
        for (const auto& edge : graph.neighbors(u)) {
            ++answer.scanned_arcs;
            state.improve(edge.to, cost + edge.cost);
        }
    }
}

template<class Graph>
Answer reused_bidirectional(const Graph& forward, const Graph& reverse, Workspace& left,
                            Workspace& right, Node source, Node target) {
    if (source == target) return {0, 0, 0};
    left.begin(source);
    right.begin(target);
    Answer answer;
    auto expand = [&](Workspace& current, const Workspace& other, const Graph& graph) {
        const auto [cost, u] = current.heap.front();
        current.pop();
        ++answer.settled;
        const auto opposite = other.label(u);
        if (opposite != infinity) answer.cost = std::min(answer.cost, cost + opposite);
        for (const auto& edge : graph.neighbors(u)) {
            ++answer.scanned_arcs;
            const auto candidate = cost + edge.cost;
            if (current.improve(edge.to, candidate)) {
                const auto opposite_edge = other.label(edge.to);
                if (opposite_edge != infinity) answer.cost = std::min(answer.cost, candidate + opposite_edge);
            }
        }
    };
    for (;;) {
        left.discard_stale();
        right.discard_stale();
        if (left.heap.empty() || right.heap.empty()) return answer;
        const auto min_left = left.heap.front().first;
        const auto min_right = right.heap.front().first;
        if (min_left + min_right >= answer.cost) return answer;
        if (min_left <= min_right) expand(left, right, forward);
        else expand(right, left, reverse);
    }
}

struct ReuseVariants {
    explicit ReuseVariants(Node nodes)
        : a(nodes), bl(nodes), br(nodes), c(nodes), dl(nodes), dr(nodes) {}

    Workspace a, bl, br, c, dl, dr;

    Answer query(const Variants& graph, char group, Node s, Node t) {
        switch (group) {
        case 'A': return reused_dijkstra(graph.lists, a, s, t);
        case 'B': return reused_bidirectional(graph.lists, graph.reverse_lists, bl, br, s, t);
        case 'C': return reused_dijkstra(graph.csr, c, s, t);
        case 'D': return reused_bidirectional(graph.csr, graph.reverse_csr, dl, dr, s, t);
        default: throw std::runtime_error("Unknown configuration");
        }
    }
};

bool same_answer(const Answer& a, const Answer& b) {
    return std::tie(a.cost, a.settled, a.scanned_arcs) == std::tie(b.cost, b.settled, b.scanned_arcs);
}

void verify_workspace() {
    verify_fixture();
    verify_random_graphs();
    Workspace wrap(4);
    wrap.begin(0);
    wrap.improve(1, 7);
    wrap.generation = UINT32_MAX - 1;
    wrap.begin(2);
    wrap.begin(3);
    if (wrap.label(0) != infinity || wrap.label(1) != infinity || wrap.label(2) != infinity ||
        wrap.label(3) != 0 || wrap.heap.size() != 1 || wrap.heap.front() != QueueEntry{0, 3}) {
        throw std::runtime_error("Workspace generation wrap failed");
    }

    constexpr Node nodes = 9;
    std::mt19937 random(17209);
    for (unsigned trial = 0; trial < 12; ++trial) {
        InputGraph input{nodes, {{0, 1, 1}, {1, 4, 9}, {0, 2, 4}, {2, 3, 0}, {3, 4, 1}}};
        for (unsigned i = 0; i < trial * 3; ++i) {
            input.arcs.push_back({static_cast<Node>(random() % (nodes - 1)),
                                  static_cast<Node>(random() % (nodes - 1)),
                                  static_cast<Weight>(random() % 12)});
        }
        const Variants graph(input);
        ReuseVariants work(nodes);
        for (Node s = 0; s < nodes; ++s) for (Node t = 0; t < nodes; ++t) {
            for (char group : groups) {
                if (!same_answer(graph.query(group, s, t), work.query(graph, group, s, t))) {
                    throw std::runtime_error("Workspace repeated-query check failed");
                }
            }
        }
    }
    std::cout << "PASS: frozen solver checks, generation wrap, and 3888 reused query work/answer comparisons\n";
}

void ablation(const char* path, const char* warmup_path, const char* plan_path, unsigned seed) {
    auto input = read_graph(path);
    const Variants graph(input);
    decltype(input.arcs){}.swap(input.arcs);
    ReuseVariants work(graph.nodes);
    const auto warmups = read_plan(warmup_path, graph.nodes);
    const auto plan = read_plan(plan_path, graph.nodes);
    for (const auto& row : warmups) for (char group : row.order) {
        const auto fresh = graph.query(group, row.from, row.to);
        if (fresh.cost != row.expected || !same_answer(fresh, work.query(graph, group, row.from, row.to))) {
            throw std::runtime_error("Workspace warmup mismatch");
        }
    }
    struct Observation { char group; bool reuse; std::int64_t ns; Answer answer; };
    std::vector<Observation> measurements;
    measurements.reserve(plan.size() * groups.size() * 2);
    std::mt19937 order(seed);
    for (const auto& row : plan) for (char group : row.order) {
        const bool reuse_first = order() & 1;
        const auto run = [&](bool reuse) {
            const auto start = Clock::now();
            const auto answer = reuse ? work.query(graph, group, row.from, row.to) : graph.query(group, row.from, row.to);
            const auto end = Clock::now();
            measurements.push_back({group, reuse, std::chrono::duration_cast<std::chrono::nanoseconds>(end - start).count(), answer});
            return answer;
        };
        const auto first = run(reuse_first);
        const auto second = run(!reuse_first);
        if (first.cost != row.expected || !same_answer(first, second)) throw std::runtime_error("Ablation mismatch");
    }
    std::cout << "round,query,source,target,slot,group,workspace,latency_ns,distance,settled,scanned_arcs\n";
    std::size_t i = 0;
    for (const auto& row : plan) for (unsigned slot = 1; slot <= 8; ++slot) {
        const auto& m = measurements[i++];
        std::cout << row.round << ',' << row.query_id << ',' << row.from + 1 << ',' << row.to + 1 << ',' << slot
                  << ',' << m.group << ',' << (m.reuse ? "reuse" : "fresh") << ',' << m.ns << ',' << m.answer.cost
                  << ',' << m.answer.settled << ',' << m.answer.scanned_arcs << '\n';
    }
    std::cerr << "Retained heap capacities (entries):";
    for (auto* state : {&work.a, &work.bl, &work.br, &work.c, &work.dl, &work.dr}) std::cerr << ' ' << state->heap.capacity();
    std::cerr << '\n';
}

void scan_work(const char* path, const char* points) {
    auto input = read_graph(path);
    const Lists graph(input.nodes, input.arcs, false);
    Workspace work(input.nodes);
    std::ifstream file(points);
    if (!file) throw std::runtime_error("Cannot open scan candidates");
    unsigned id;
    std::uint64_t s, t;
    std::cout << "query,source,target,distance,scanned_arcs\n";
    while (file >> id >> s >> t) {
        const auto answer = reused_dijkstra(graph, work, vertex(s, input.nodes), vertex(t, input.nodes));
        if (answer.cost != infinity) {
            std::cout << id << ',' << s << ',' << t << ',' << answer.cost << ',' << answer.scanned_arcs << '\n';
        }
    }
    if (!file.eof()) throw std::runtime_error("Invalid scan candidates");
}

void memory_sample(const char* phase, std::size_t graph_bytes) {
    PROCESS_MEMORY_COUNTERS_EX info{};
    if (!GetProcessMemoryInfo(GetCurrentProcess(), reinterpret_cast<PROCESS_MEMORY_COUNTERS*>(&info), sizeof(info))) {
        throw std::runtime_error("GetProcessMemoryInfo failed");
    }
    std::cout << phase << ',' << info.PrivateUsage << ',' << info.WorkingSetSize << ',' << graph_bytes << '\n';
}

template<class Graph>
void graph_memory(const char* path, bool reverse) {
    std::cout << "phase,private_bytes,working_set_bytes,graph_capacity_bytes\n";
    memory_sample("startup", 0);
    auto input = read_graph(path);
    memory_sample("input_loaded", 0);
    const Graph forward(input.nodes, input.arcs, false);
    std::optional<Graph> backward;
    if (reverse) backward.emplace(input.nodes, input.arcs, true);
    const auto bytes = forward.bytes() + (backward ? backward->bytes() : 0);
    memory_sample("graph_built", bytes);
    decltype(input.arcs){}.swap(input.arcs);
    memory_sample("input_released", bytes);
}

int main(int argc, char** argv) {
    try {
        if (argc == 2 && std::string(argv[1]) == "--self-test") verify_workspace();
        else if (argc == 6 && std::string(argv[1]) == "--ablation") ablation(argv[2], argv[3], argv[4], std::stoul(argv[5]));
        else if (argc == 4 && std::string(argv[1]) == "--scan") scan_work(argv[2], argv[3]);
        else if (argc == 4 && std::string(argv[1]) == "--only") {
            const std::string group = argv[2];
            if (group == "A" || group == "B") graph_memory<Lists>(argv[3], group == "B");
            else if (group == "C" || group == "D") graph_memory<Csr>(argv[3], group == "D");
            else throw std::runtime_error("Expected group A, B, C, or D");
        } else throw std::runtime_error("Use --self-test, --ablation, --scan, or --only");
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
