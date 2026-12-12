#include <algorithm>
#include <array>
#include <chrono>
#include <cstdint>
#include <fstream>
#include <functional>
#include <iostream>
#include <limits>
#include <queue>
#include <random>
#include <span>
#include <sstream>
#include <stdexcept>
#include <string>
#include <tuple>
#include <utility>
#include <vector>

using Node = std::uint32_t;
using Weight = std::uint32_t;
using Distance = std::uint64_t;
using QueueEntry = std::pair<Distance, Node>;
using Clock = std::chrono::steady_clock;
constexpr auto infinity = std::numeric_limits<Distance>::max() / 4;
constexpr std::array groups{'A', 'B', 'C', 'D'};

struct Arc { Node from, to; Weight cost; };
struct Edge { Node to; Weight cost; };

struct InputGraph {
    Node nodes = 0;
    std::vector<Arc> arcs;
};

InputGraph read_graph(const char* path) {
    std::ifstream source(path);
    if (!source) throw std::runtime_error("Cannot open graph");
    InputGraph graph;
    std::uint64_t expected_arcs = 0;
    Weight max_weight = 0;
    for (std::string line; std::getline(source, line);) {
        std::istringstream record(line);
        char kind = 0;
        if (!(record >> kind) || kind == 'c') continue;
        if (kind == 'p') {
            std::string format;
            std::uint64_t nodes;
            if (graph.nodes || !(record >> format >> nodes >> expected_arcs) ||
                format != "sp" || nodes == 0 || nodes > UINT32_MAX || expected_arcs > UINT32_MAX) {
                throw std::runtime_error("Invalid DIMACS header");
            }
            graph.nodes = static_cast<Node>(nodes);
            graph.arcs.reserve(expected_arcs);
        } else if (kind == 'a') {
            std::int64_t from, to, cost;
            if (!(record >> from >> to >> cost) || from < 1 || to < 1 ||
                from > graph.nodes || to > graph.nodes || cost < 0 || cost > UINT32_MAX ||
                graph.arcs.size() >= expected_arcs) {
                throw std::runtime_error("Invalid DIMACS arc");
            }
            graph.arcs.push_back({static_cast<Node>(from - 1), static_cast<Node>(to - 1),
                                  static_cast<Weight>(cost)});
            max_weight = std::max(max_weight, static_cast<Weight>(cost));
        } else {
            throw std::runtime_error("Unexpected DIMACS record type");
        }
    }
    if (graph.nodes == 0 || graph.arcs.size() != expected_arcs) {
        throw std::runtime_error("DIMACS arc count does not match declared graph");
    }
    // Leave room for a sum of two route labels and a sentinel for unreachable nodes.
    if (static_cast<Distance>(graph.nodes) * max_weight >= infinity / 2) {
        throw std::runtime_error("Graph exceeds distance bounds");
    }
    return graph;
}

struct Lists {
    std::vector<std::vector<Edge>> lists;

    Lists(Node nodes, const std::vector<Arc>& arcs, bool reverse) : lists(nodes) {
        std::vector<std::size_t> counts(nodes);
        for (const auto& arc : arcs) ++counts[reverse ? arc.to : arc.from];
        for (Node u = 0; u < nodes; ++u) lists[u].reserve(counts[u]);
        for (const auto& arc : arcs) {
            lists[reverse ? arc.to : arc.from].push_back({reverse ? arc.from : arc.to, arc.cost});
        }
    }

    std::span<const Edge> neighbors(Node u) const { return lists[u]; }
    std::size_t bytes() const {
        std::size_t total = lists.capacity() * sizeof(std::vector<Edge>);
        for (const auto& list : lists) total += list.capacity() * sizeof(Edge);
        return total;
    }
};

struct Csr {
    std::vector<std::uint32_t> offsets;
    std::vector<Edge> edges;

    Csr(Node nodes, const std::vector<Arc>& arcs, bool reverse)
        : offsets(static_cast<std::size_t>(nodes) + 1), edges(arcs.size()) {
        for (const auto& arc : arcs) {
            ++offsets[static_cast<std::size_t>(reverse ? arc.to : arc.from) + 1];
        }
        for (std::size_t i = 1; i < offsets.size(); ++i) offsets[i] += offsets[i - 1];
        auto insert_at = offsets;
        // Inserting in source order keeps each vertex's traversal order identical to Lists.
        for (const auto& arc : arcs) {
            edges[insert_at[reverse ? arc.to : arc.from]++] = {reverse ? arc.from : arc.to, arc.cost};
        }
    }

    std::span<const Edge> neighbors(Node u) const {
        return std::span(edges).subspan(offsets[u], offsets[static_cast<std::size_t>(u) + 1] - offsets[u]);
    }
    std::size_t bytes() const {
        return offsets.capacity() * sizeof(std::uint32_t) + edges.capacity() * sizeof(Edge);
    }
};

struct Answer {
    Distance cost = infinity;
    std::uint64_t settled = 0;
    std::uint64_t scanned_arcs = 0;
};

struct Frontier {
    std::vector<Distance> labels;
    std::priority_queue<QueueEntry, std::vector<QueueEntry>, std::greater<>> queue;

    Frontier(Node nodes, Node source) : labels(nodes, infinity) {
        labels[source] = 0;
        queue.emplace(0, source);
    }
    void discard_stale() {
        while (!queue.empty() && queue.top().first != labels[queue.top().second]) queue.pop();
    }
    bool improve(Node node, Distance cost) {
        if (cost >= labels[node]) return false;
        labels[node] = cost;
        queue.emplace(cost, node);
        return true;
    }
};

template<class Graph>
Answer dijkstra(const Graph& graph, Node nodes, Node source, Node target) {
    if (source == target) return {0, 0, 0};
    Frontier state(nodes, source);
    Answer answer;
    for (;;) {
        state.discard_stale();
        if (state.queue.empty()) return answer;
        const auto [cost, u] = state.queue.top();
        state.queue.pop();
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
Answer bidirectional(const Graph& forward, const Graph& reverse, Node nodes, Node source, Node target) {
    if (source == target) return {0, 0, 0};
    Frontier left(nodes, source), right(nodes, target);
    Answer answer;
    auto expand = [&](Frontier& current, const Frontier& other, const Graph& graph) {
        const auto [cost, u] = current.queue.top();
        current.queue.pop();
        ++answer.settled;
        if (other.labels[u] != infinity) answer.cost = std::min(answer.cost, cost + other.labels[u]);
        for (const auto& edge : graph.neighbors(u)) {
            ++answer.scanned_arcs;
            const auto candidate = cost + edge.cost;
            if (current.improve(edge.to, candidate) && other.labels[edge.to] != infinity) {
                answer.cost = std::min(answer.cost, candidate + other.labels[edge.to]);
            }
        }
    };
    for (;;) {
        left.discard_stale();
        right.discard_stale();
        if (left.queue.empty() || right.queue.empty()) return answer;
        const auto min_left = left.queue.top().first;
        const auto min_right = right.queue.top().first;
        // A discovered meeting gives an upper bound. The frontier minima give a
        // lower bound on any route that has yet to connect the two searches.
        if (min_left + min_right >= answer.cost) return answer;
        if (min_left <= min_right) expand(left, right, forward);
        else expand(right, left, reverse);
    }
}

struct Variants {
    Node nodes;
    std::array<std::int64_t, 4> build_ns{};
    Lists lists, reverse_lists;
    Csr csr, reverse_csr;

    explicit Variants(const InputGraph& input)
        : nodes(input.nodes),
          lists(build<Lists>(input, false, build_ns[0])),
          reverse_lists(build<Lists>(input, true, build_ns[1])),
          csr(build<Csr>(input, false, build_ns[2])),
          reverse_csr(build<Csr>(input, true, build_ns[3])) {}

    Answer query(char group, Node source, Node target) const {
        switch (group) {
        case 'A': return dijkstra(lists, nodes, source, target);
        case 'B': return bidirectional(lists, reverse_lists, nodes, source, target);
        case 'C': return dijkstra(csr, nodes, source, target);
        case 'D': return bidirectional(csr, reverse_csr, nodes, source, target);
        default: throw std::runtime_error("Unknown configuration");
        }
    }

private:
    template<class Graph>
    static Graph build(const InputGraph& input, bool reverse, std::int64_t& elapsed) {
        const auto start = Clock::now();
        Graph graph(input.nodes, input.arcs, reverse);
        elapsed = std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - start).count();
        return graph;
    }
};

void verify_fixture() {
    // An early meeting via 1 has cost 10. The optimal 0-2-3-4 route has cost 5.
    const InputGraph fixture{6, {{0, 1, 1}, {1, 4, 9}, {0, 2, 4}, {2, 3, 0},
                                {3, 4, 1}, {0, 2, 8}, {4, 1, 2}}};
    const Variants graph(fixture);
    const std::array<std::tuple<Node, Node, Distance>, 5> cases{{
        {0, 4, 5}, {4, 0, infinity}, {2, 3, 0}, {5, 5, 0}, {5, 4, infinity},
    }};
    for (char group : groups) {
        for (const auto [from, to, expected] : cases) {
            if (graph.query(group, from, to).cost != expected) {
                throw std::runtime_error("Directed fixture failed");
            }
        }
    }
}

void verify_random_graphs() {
    constexpr Node count = 9;
    std::mt19937 random(67523);
    for (int trial = 0; trial < 12; ++trial) {
        InputGraph input{count, {}};
        std::array<std::array<Distance, count>, count> distances;
        for (Node u = 0; u < count; ++u) {
            distances[u].fill(infinity);
            distances[u][u] = 0;
        }
        for (int i = 0; i < 9 + 3 * trial; ++i) {
            const auto u = static_cast<Node>(random() % count);
            const auto v = static_cast<Node>(random() % count);
            const auto w = static_cast<Weight>(random() % 11);
            input.arcs.push_back({u, v, w});
            distances[u][v] = std::min(distances[u][v], static_cast<Distance>(w));
        }
        // Independent all-pairs oracle on small directed graphs.
        for (Node k = 0; k < count; ++k) for (Node u = 0; u < count; ++u) {
            for (Node v = 0; v < count; ++v) {
                distances[u][v] = std::min(distances[u][v], distances[u][k] + distances[k][v]);
            }
        }
        const Variants graph(input);
        for (Node u = 0; u < count; ++u) for (Node v = 0; v < count; ++v) {
            for (const char group : groups) {
                if (graph.query(group, u, v).cost != distances[u][v]) {
                    throw std::runtime_error("Floyd-Warshall oracle mismatch");
                }
            }
        }
    }
}

Node vertex(std::uint64_t external, Node nodes) {
    if (external == 0 || external > nodes) throw std::runtime_error("Query endpoint out of bounds");
    return static_cast<Node>(external - 1);
}

void classify(const char* graph_path, const char* queries_path) {
    const auto input = read_graph(graph_path);
    const Lists graph(input.nodes, input.arcs, false);
    std::ifstream queries(queries_path);
    if (!queries) throw std::runtime_error("Cannot open candidate file");
    std::cout << "candidate,source,target,distance\n";
    std::uint64_t id, from, to;
    while (queries >> id >> from >> to) {
        const auto answer = dijkstra(graph, input.nodes, vertex(from, input.nodes), vertex(to, input.nodes));
        std::cout << id << ',' << from << ',' << to << ',';
        if (answer.cost != infinity) std::cout << answer.cost;
        std::cout << '\n';
    }
    if (!queries.eof()) throw std::runtime_error("Invalid candidate query");
}

struct PlannedQuery {
    unsigned round;
    unsigned query_id;
    Node from, to;
    Distance expected;
    std::string order;
};

std::vector<PlannedQuery> read_plan(const char* path, Node nodes) {
    std::ifstream source(path);
    if (!source) throw std::runtime_error("Cannot open query plan");
    std::vector<PlannedQuery> plan;
    for (std::string line; std::getline(source, line);) {
        std::istringstream row(line);
        PlannedQuery item{};
        std::uint64_t from, to;
        if (!(row >> item.round >> item.query_id >> from >> to >> item.expected >> item.order) ||
            item.query_id == 0 || from == to || item.expected >= infinity ||
            !std::is_permutation(item.order.begin(), item.order.end(), groups.begin(), groups.end())) {
            throw std::runtime_error("Invalid query plan row");
        }
        item.from = vertex(from, nodes);
        item.to = vertex(to, nodes);
        plan.push_back(std::move(item));
    }
    if (plan.empty()) throw std::runtime_error("Empty query plan");
    return plan;
}

void benchmark(const char* graph_path, const char* warmup_path, const char* schedule_path) {
    auto input = read_graph(graph_path);
    const auto arc_count = input.arcs.size();
    const Variants graph(input);
    std::vector<Arc>().swap(input.arcs);
    const auto warmups = read_plan(warmup_path, graph.nodes);
    const auto schedule = read_plan(schedule_path, graph.nodes);

    struct Observation { char group; std::int64_t ns; Answer answer; };
    std::vector<Observation> measurements;
    measurements.reserve(schedule.size() * groups.size());
    for (const auto& item : warmups) {
        for (const char group : item.order) {
            if (graph.query(group, item.from, item.to).cost != item.expected) {
                throw std::runtime_error("Warmup distance mismatch");
            }
        }
    }
    for (const auto& item : schedule) {
        for (const char group : item.order) {
            const auto start = Clock::now();
            const auto answer = graph.query(group, item.from, item.to);
            const auto end = Clock::now();
            if (answer.cost != item.expected) throw std::runtime_error("Formal distance mismatch");
            measurements.push_back(
                {group, std::chrono::duration_cast<std::chrono::nanoseconds>(end - start).count(), answer});
        }
    }
    // Serialize only after all queries so logging cannot change the measurement window.
    std::cerr << graph.nodes << ',' << arc_count << ','
              << graph.lists.bytes() << ',' << graph.reverse_lists.bytes() << ','
              << graph.csr.bytes() << ',' << graph.reverse_csr.bytes() << ','
              << sizeof(Distance) * graph.nodes << ',' << warmups.size() * groups.size();
    for (const auto ns : graph.build_ns) std::cerr << ',' << ns;
    std::cerr << '\n';
    std::cout << "round,query,source,target,group,latency_ns,distance,settled,scanned_arcs\n";
    std::size_t i = 0;
    for (const auto& item : schedule) {
        for (std::size_t j = 0; j < groups.size(); ++j) {
            const auto& row = measurements[i++];
            std::cout << item.round << ',' << item.query_id << ',' << item.from + 1 << ',' << item.to + 1
                      << ',' << row.group << ',' << row.ns << ',' << row.answer.cost << ','
                      << row.answer.settled << ',' << row.answer.scanned_arcs << '\n';
        }
    }
}

int main(int argc, char** argv) {
    try {
        verify_fixture();
        if (argc == 2 && std::string(argv[1]) == "--self-test") {
            verify_random_graphs();
            std::cout << "PASS: 20 directed fixture cases\n";
            std::cout << "PASS: 3888 comparisons to Floyd-Warshall on 12 directed graphs\n";
            return 0;
        }
        if (argc == 4 && std::string(argv[1]) == "--classify") {
            classify(argv[2], argv[3]);
            return 0;
        }
        if (argc == 5 && std::string(argv[1]) == "--formal") {
            benchmark(argv[2], argv[3], argv[4]);
            return 0;
        }
        if (argc != 3) throw std::runtime_error("Usage: route_bench GRAPH.gr QUERY_COUNT");
        const auto query_count = std::stoul(argv[2]);
        if (query_count < 1 || query_count > 5000) throw std::runtime_error("Query count out of range");
        auto input = read_graph(argv[1]);
        const auto arc_count = input.arcs.size();
        const Variants graph(input);
        input.arcs = {};
        if (graph.nodes < 2) throw std::runtime_error("Input needs at least two nodes");
        std::cerr << graph.nodes << ',' << arc_count << ','
                  << graph.lists.bytes() << ',' << graph.reverse_lists.bytes() << ','
                  << graph.csr.bytes() << ',' << graph.reverse_csr.bytes() << '\n';

        std::mt19937 generator(20261206);
        std::uniform_int_distribution<Node> pick(0, graph.nodes - 1);
        for (char group : groups) for (int i = 0; i < 4; ++i) {
            const auto from = pick(generator), to = pick(generator);
            if (graph.query(group, from, to).settled > 2ULL * graph.nodes) {
                throw std::runtime_error("Invalid warm-up scan count");
            }
        }
        std::cout << "query,source,target,group,latency_ns,distance,settled,scanned_arcs\n";
        for (unsigned long i = 0; i < query_count; ++i) {
            const auto from = pick(generator);
            auto to = pick(generator);
            while (to == from) to = pick(generator);
            std::array<Answer, 4> answers;
            std::array<std::int64_t, 4> elapsed;
            auto order = groups;
            std::shuffle(order.begin(), order.end(), generator);
            for (char group : order) {
                const auto started = std::chrono::steady_clock::now();
                const auto answer = graph.query(group, from, to);
                const auto ended = std::chrono::steady_clock::now();
                const auto index = static_cast<std::size_t>(group - 'A');
                answers[index] = answer;
                elapsed[index] = std::chrono::duration_cast<std::chrono::nanoseconds>(ended - started).count();
            }
            for (char group : order) {
                const auto index = static_cast<std::size_t>(group - 'A');
                const auto& answer = answers[index];
                if (answer.cost != answers[0].cost) throw std::runtime_error("Distance mismatch");
                std::cout << i + 1 << ',' << from + 1 << ',' << to + 1 << ',' << group << ','
                          << elapsed[index] << ',';
                if (answer.cost != infinity) std::cout << answer.cost;
                std::cout << ',' << answer.settled << ',' << answer.scanned_arcs << '\n';
            }
        }
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
