# 城市路网最短路径查询优化：双向 Dijkstra 与 CSR 内存布局的对照实验

本实验以纽约历史路网的 264,346 个顶点和 733,846 条有向边为输入，比较双向 Dijkstra 与 CSR 布局对点到点精确最短距离查询的影响。算法与布局构成四组对照，在短、中、长三档各 100 个点对上各测五轮。首批三档等量混合负载的 P95 从 **26.875 ms 降至 18.056 ms**，降低 **32.81%**。中、长档分别降低 **46.04%** 和 **28.33%**，短档增加 **79.80%**。

为解释短档退化，另行采集用户态调用栈，约 **84%–85%** 的短档样本归入距离表构造。随后复用距离表和堆缓冲，短档四组的 P95 从 **514.3–897.9 µs** 降至 **10.8–19.3 µs**，距离和搜索计数逐点一致。分桶结果显示，复用后双向搜索在更小的工作量区间就获得多数点对的收益。内存方面，单向 CSR 的邻接容器容量降低 **43.28%**，隔离进程建图的私有提交增量从 **15.047 MiB** 降至 **6.625 MiB**，降低 **55.97%**。双向 CSR 的容器容量较单向邻接表高 **13.44%**，本机建图私有提交增量低 **11.92%**。

## 1. 负载与性能指标

### 1.1 业务场景与查询接口

配送调度在给订单挑选配送点时，可以用路网距离比较多个候选点到收货地址的距离。每次比较都可能触发一条点到点查询，慢查询会拖长该次决策等待结果的时间。相同的查询也可用于导航服务的距离估算。本实验从已经确定的起终点路口编号开始，计量本地距离求解函数。完整的业务链路还涉及地图匹配、转向限制、实时路况、路径生成和网络传输。

道路图记为 $G=(V,E)$，路口为顶点，路段为有向边，边权为该路段的距离。请求输入一对**有序**顶点编号 `(source, target)`。求解器在原图允许的方向上搜索，返回所有可行路径中最小的累计边权。起终点相同时返回 0，无可行路径时返回不可达。例如首批的第 1070 号查询从 `148188` 到 `148170`，精确距离为 `425`，独立的 Python 最短路实现也返回该数值。所有方案都须遵守同一输出语义，实验以逐条精确一致为比较延迟的前提。 [冻结的正式点对][cohort] · [独立求解校验][checks]

### 1.2 路网来源与规模

使用第九届 DIMACS 最短路径挑战赛的纽约距离图，原始道路来自 TIGER/Line。本实验使用 Graphty 的存档，以 SHA-256 锁定输入快照。脚本从中读取拓扑和整数边权并生成统一的 DIMACS 文本图。记录 `a u v w` 表示从 `u` 到 `v`、权重为 `w` 的有向边。四组从同一份文本图建图，双向搜索需要的反向图通过逐边交换起终点构造，边权保持一致。 [DIMACS 路网数据][dimacs] · [存档说明][mirror] · [图构建与校验代码][graph-loader]

标准化后的图有 **264,346 个顶点、733,846 条有向边**，平均每个顶点约有 **2.78 条出边**。边权范围是 **1–36,946**，单条边权以无符号 32 位整数存储，路径距离以无符号 64 位整数累计。正文中的查询距离沿用存档的整数单位。点对分档使用这个权重下的最短路距离。 [数据身份、权重范围与哈希][protocol]

### 1.3 点对来源与距离分档

为了覆盖局部查询和跨区域查询，本实验用固定种子生成 **800 个全图均匀点对**，另沿图上的真实出边随机游走生成 **400 个局部点对**，每次计划游走 **2–16 步**。生成时跳过重复点对和起终点相同的情况，使用基线离线计算候选的精确距离。实际 1,200 个候选均可达，按距离排序等分成三档，同距离按候选号排序。每档抽取 100 个正式点对，再从未入选候选中取 5 个预热点对。游走用于生成终点，分档依据是重新求出的最短距离。 [冻结协议及各档来源][protocol]

| 距离档 | 正式点对数 | 本批入选点对来源 | 入选距离范围（数据集单位） |
| --- | ---: | --- | ---: |
| 短 | 100 | 局部游走 | 425–19,321 |
| 中 | 100 | 全图均匀抽样 | 97,179–481,902 |
| 长 | 100 | 全图均匀抽样 | 485,455–1,210,043 |

同档四组使用同一批点对，可以作配对对照。档间表现同时受距离、端点位置和抽样方式影响。全文的「混合负载」由短、中、长三档等量合并，用来比较固定请求组合。实际业务的请求分布变化时，整体 P95 也会变化。第 4.7 节另加按扫描边数分桶的样本，分析距离分档之间的工作量变化。 [首批样本与执行协议][protocol] · [补充点对][sweep-cohort]

### 1.4 指标与计时边界

主指标是单请求的**墙钟延迟**。正式实验一次只处理一条查询，用 `steady_clock` 对求解函数从调用到返回的全过程计时，包含距离表和堆的创建、搜索期间的更新及其释放。读图、建图、预热、结果校验和日志写入位于单次计时区间之外。这个口径适用于单线程求解，服务排队与并发吞吐需要另行压测。补充消融将常驻工作区的首次创建放在计时外，每次查询的重置、堆操作和扩容仍计时。 [正式计时代码][timer] · [补测计时代码][workspace-driver]

| 指标 | 统计口径 | 解释用途 |
| --- | --- | --- |
| P50 延迟 | 单档单组 500 次计时的中位数 | 描述典型的单次求解开销 |
| P95 延迟 | 将 $n$ 条计时升序排列，取第 $\lceil 0.95n \rceil$ 条。单档取第 475 条，三档等量混合后取 1,500 条中的第 1,425 条 | 描述请求尾部，检验优化是否改善较慢查询 |
| 精确距离 | 每次核对返回的累计整数距离。边界自检还覆盖不可达和同点 | 约束比较为同一查询语义 |
| 定距点数、扫描边数 | `settled` 统计定距次数，`scanned_arcs` 统计邻接遍历访问的有向边，涵盖松弛未更新的边。双向计数为两个方向的合计 | 分辨搜索量变化和相同搜索量下的布局收益 |
| 建图时间、内存 | 建图耗时单独测量。容器容量按所需邻接结构核算，隔离进程另测建图私有提交增量和工作集增量 | 衡量部署时的图构建和内存成本 |
| 调用栈样本占比 | 独立采样批次按窗口统计调用路径的样本占比 | 定位热点，用于提出待验证的归因 |

每个点对测五轮。表中的 P50/P95 以合并后的原始请求计时计算，逐轮分位数用来观察波动。正式实验的分档与混合汇总采用 P95 加速比，即基线 P95 除以对照组 P95。第 4.7 节按工作量分桶时，先对每个点对用基线的五轮中位延迟除以对照组的五轮中位延迟，再取桶内比值的中位数。两种加速比大于 1 均表示对照组更快。逐点胜率是对照组五轮中位延迟低于基线的点对比例。 [首批原始计时][raw] · [首批汇总][summary] · [两批复算][audit]

## 2. 两项优化及实现

### 2.1 基线与瓶颈

基线 A 用二叉最小堆维护候选顶点，堆项按 `(距离, 顶点编号)` 排序。`Frontier` 构造时用 `infinity` 初始化整张图的距离表，将搜索起点的标签设为 0。松弛成功时，`improve` 更新标签并插入新堆项。`discard_stale` 在读取堆顶前弹出与当前标签不一致的旧堆项，省去在堆内定位旧记录并修改其距离的操作。距离以 64 位整数累计。 [搜索状态源码][frontier]

```cpp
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
```

如果顶点 `v` 的标签从 9 改善到 5，堆里会暂时同时保留 `(9, v)` 和 `(5, v)`。旧记录 `(9, v)` 到达堆顶时，`discard_stale` 根据 `labels[v]` 已为 5 将其弹出。

`dijkstra` 每轮取出最小有效标签。终点出堆时，其距离已经确定，函数立即返回。其余情况下，函数遍历当前顶点的出边，以 `cost + edge.cost` 尝试松弛邻居。`settled` 统计完成定距的顶点数，`scanned_arcs` 统计访问的出边数，包含松弛失败的边。队列耗尽时，`Answer` 的默认距离 `infinity` 表示不可达。 [单向 Dijkstra 源码][single]

```cpp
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
```

首批样本中，A 在短档的扫描边数中位数为 72，P50 为 0.414 ms。长档对应 558,792 条边和 21.221 ms。短档访问的边很少，每次求解仍会分配并初始化整张图的距离表。长档会执行大量邻接遍历、边松弛和堆更新，因此有较多空间通过缩小搜索范围和改变图布局降低耗时。这里用访问量与同点对延迟定位改进方向，第 4.5 节用调用栈采样检查这些开销集中在哪些代码路径。 [首批正式汇总][summary]

### 2.2 算法层改进为双向 Dijkstra

`bidirectional` 在同一线程内维护两份 `Frontier`。正向从起点沿原图出边搜索，反向从终点沿反转图出边搜索，反向标签表示原图中从该顶点到终点的已知距离。每轮选择较小的有效堆顶来扩展，相等时优先正向。`expand` 在顶点出堆及邻居标签改善时查看对侧标签。两侧在同一顶点都有有限标签时，就用两侧标签之和更新已知路线长度上界 μ，代码中存于 `answer.cost`。 [双向 Dijkstra 源码][dual]

```cpp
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
```

在边权非负时，Dijkstra 的有效堆顶是该方向尚未定距顶点的距离下界。如果一条最短路经过两侧共同定距的顶点，或经过一条从正向已定距顶点进入反向已定距顶点的边，搜索会在相应的定距或松弛操作中得到这条最短路的长度。其余情况下，最短路上存在两侧都尚未定距的顶点，经过该点的前后两段代价之和至少为两个有效堆顶的距离之和。因此，当 `min_left + min_right >= answer.cost` 时，当前上界就是最短距离。实验用 A/B 和 C/D 对照衡量这项改动，并用扫描边数判断节省的搜索量。 [Goldberg 与 Werneck 的终止条件][bidirectional]

#### 手算示例

向正式自检中的六节点有向图查询 `0 → 4`。箭头上的数字是边权，顶点 `5` 无邻接边。 [自检用例源码][fixture]

```text
0 --1--> 1 --9--> 4
0 --4--> 2 --0--> 3 --1--> 4
0 --8--> 2
4 --2--> 1
```

表中记录每次扩展之后两个有效堆顶的距离，以及已知路线长度上界 μ。

| 操作 | 正向堆顶 | 反向堆顶 | μ | 标签更新与路线拼接 |
| --- | ---: | ---: | ---: | --- |
| 初始化 | 0 | 0 | ∞ | 正向放入 `0`，反向放入 `4` |
| 正向扩展 `0` | 1 | 0 | ∞ | 到 `1` 的标签为 1，到 `2` 的标签为 4 |
| 反向扩展 `4` | 1 | 1 | 10 | 到 `1` 的反向标签为 9，首次在 `1` 拼出长度 `1 + 9 = 10` 的路线 |
| 正向扩展 `1` | 4 | 1 | 10 | 两堆顶原先同为 1，按代码优先正向，在 `4` 拼出同样长度的路线 |
| 反向扩展 `3` | 4 | 1 | 5 | 沿权重为 0 的反向边到 `2`，在 `2` 拼出长度 `4 + 1 = 5` 的路线 |

下一轮先检查停止条件。此时 `4 + 1 ≥ 5`，函数返回路线 `0 → 2 → 3 → 4` 的长度 5。四组实现都在自检中核对了这个结果。 [正式自检记录][checks]

### 2.3 内存布局层使用 CSR

邻接表给每个顶点一份 `std::vector<Edge>`，预先统计度数并按度数预留边数组空间。CSR 将各顶点的出边数记到 `offsets[u + 1]`，做前缀和后得到长度为 $|V|+1$ 的偏移数组。顶点 `u` 的出边占据连续数组中的左闭右开区间 `[offsets[u], offsets[u + 1])`。建图时用 `insert_at` 保存各顶点的写入游标，按输入顺序写入目的点和权重。构建反向 CSR 时交换源点和目的点，保留边权。`neighbors` 用 `std::span` 返回该区间的只读视图，查询直接遍历原数组。 [CSR 源码][csr]

```cpp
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
```

以上面的六节点图为例，正向 CSR 的数组如下。每个边元素为 `(目的点, 边权)`，顶点 `0` 的三条出边排在 `[0, 3)` 内，两条通向 `2` 的平行边各占一项。`offsets[5]` 和 `offsets[6]` 同为 7，所以顶点 `5` 的区间为空。

```text
offsets = [0, 3, 4, 5, 6, 7, 7]
edges   = [(1,1), (2,4), (2,8), (4,9), (3,0), (4,1), (1,2)]
```

CSR 省掉每顶点的独立容器和数据分配，也使跨顶点的边数据更紧凑。邻接表与 CSR 对外提供相同的 `neighbors(u)` 接口，A/C 共用 `dijkstra`，B/D 共用 `bidirectional`。同算法的两组保持邻接边遍历顺序相同，因此先检查它们每次扫描的边数、定距点数和答案相同，再比较延迟与图容量。该设计能区分搜索量变化和布局变化。缓存命中率未单独采集，局部性作为可能的解释。 [四组调用入口][variants]

## 3. 实验设计与正确性

采用 $2 \times 2$ 因子对照设计，两个因素分别是搜索算法和邻接数据布局。A/B 和 C/D 只切换算法。A/C 和 B/D 只切换邻接表示。A/D 给出两项优化组合后的结果。

| 组别 | 搜索算法 | 图的内存布局 | 求解使用的图 |
| --- | --- | --- | --- |
| A | 单向 Dijkstra | 邻接表 | 正向 |
| B | 双向 Dijkstra | 邻接表 | 正向和反向 |
| C | 单向 Dijkstra | CSR | 正向 |
| D | 双向 Dijkstra | CSR | 正向和反向 |

**测量环境与执行顺序。** 在 Ryzen 9 9955HX 笔记本上运行，Windows 11 构建 26300，32 个可见逻辑处理器，系统可见内存 15.19 GiB。使用 GCC 16.2.0、C++20 和 `-O3`。两批均插电并使用 Silent 电源方案。单进程串行执行请求，无线程绑定。按第 1.3 节的设计冻结 300 个正式点对和 15 个预热点对。每组先执行预热，然后按第 1.4 节的口径计时五轮。每轮打乱点对顺序，并为每个点对打乱四组的执行顺序，以减弱组序和缓存残留的影响。输入、源码、组序及其哈希在正式子进程启动前落盘。 [协议与组序口径][protocol] · [机器记录][environment]

**正确性。** 手算有向图有 20 项校验，覆盖平行边、零权边、同点、不可达和首次相遇得到次优解。12 个小图上使用 Floyd–Warshall 独立比较四组的全部点对，共 3,888 项。另外用独立的 Python 实现核对 12 个正式点对。每次查询核对精确整数距离，每个点对的同算法配置还核对定距点数与扫描边数。首批与复跑的 12,000 条正式记录全部通过，独立脚本从 CSV 重算所有分位数、逐轮比值及逐点胜出次数。 [首批正确性记录][checks] · [两批独立审计][audit]

## 4. 结果与性能解释

### 4.1 首批延迟

表中每格为 **P50 / P95（ms）**。混合档将三个档位等量合并，用于描述本实验的固定点对组合。

| 距离档 | A 单向邻接表 | B 双向邻接表 | C 单向 CSR | D 双向 CSR |
| --- | ---: | ---: | ---: | ---: |
| 短 | 0.414 / 0.492 | 0.758 / 0.893 | 0.418 / 0.501 | 0.761 / 0.885 |
| 中 | 7.147 / 19.779 | 4.967 / 12.659 | 5.787 / 16.745 | 4.089 / 10.673 |
| 长 | 21.221 / 28.936 | 17.779 / 25.378 | 17.444 / 23.883 | 14.622 / 20.740 |
| 混合 | 6.884 / 26.875 | 4.771 / 22.327 | 5.693 / 22.014 | 4.012 / 18.056 |

![首批正式测量的各档 P95 延迟与扫描边数](figures/formal_results.png)

图 1　纵轴均为对数刻度。左图点为合并五轮的 P95，误差线为逐轮 P95 的最小值和最大值。右图比较相同点对下两种算法的扫描边数中位数。图表源数据见[首批原始记录][raw]与[首批汇总][summary]。

### 4.2 算法收益随负载变化

| 距离档 | 单向扫描边数中位数 | 双向扫描边数中位数 | 扫描量下降 | A/B 的 P95 加速比 | B 逐点更快的点对 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 短 | 72 | 44 | 38.89% | 0.551× | 0/100 |
| 中 | 190,855.5 | 106,913 | 43.98% | 1.562× | 84/100 |
| 长 | 558,792 | 411,243 | 26.40% | 1.140× | 75/100 |

短档的扫描边数从 72 降到 44，减少的绝对工作量很小，双向搜索仍需初始化额外的整图距离表并维护第二个堆。A/B 和 C/D 两组比较中，两个批次的 100 个短点对均未因双向搜索降低五轮中位延迟。第 4.5 节的样本将固定开销进一步定位到距离表构造和工作区释放。

中档的扫描量相对降幅最大，为 43.98%，对应的 A/B P95 加速比也最高，为 1.562×。长档单向搜索的中位扫描量约等于全图有向边数的 **76.1%**。长档双向搜索少扫描的绝对边数更多，相对降幅则为 26.40%。两端扩展范围还受路网连通性及起终点位置制约，按档观察可以看到这种相对收益的变化。 [首批比较与逐轮波动][summary]

### 4.3 布局收益和内存容量

在每个点对上，A/C 和 B/D 的定距点数与扫描边数完全相同。CSR 在中、长两档均降低 P95。首批中档 A/C 和 B/D 的 P95 延迟分别减少 **15.34%** 和 **15.69%**，长档分别减少 **17.46%** 和 **18.28%**，干净复跑的四项对照也均加快。短档 CSR 的变化较小，两次运行有正有负。对于短档，单向邻接表与单向 CSR 的速度差未呈现稳定方向。

| 组别 | 邻接结构容量（MiB） | 单请求距离表元素容量（MiB） | 两项合计（MiB） |
| --- | ---: | ---: | ---: |
| A | 11.649 | 2.017 | 13.666 |
| B | 23.298 | 4.034 | 27.332 |
| C | 6.607 | 2.017 | 8.624 |
| D | 13.214 | 4.034 | 17.248 |

容量按各配置所需的邻接容器及距离表元素计算。单方向图从 11.649 MiB 降至 6.607 MiB。D 使用两份 CSR，图容量较 A 增加 13.44%。计入距离表元素后，表内两项合计增加约 26.21%。优先队列的变动容量、分配器开销及进程的其他结构未包含在表中。正式基准进程同时保留四个邻接表示，第 4.8 节用隔离进程测量单配置的内存增量。首批仅记录一次建图时间，正向邻接表和正向 CSR 分别为 11.949 ms、3.078 ms，反向分别为 12.565 ms、3.093 ms。 [容量与构建时间记录][summary]

### 4.4 独立复跑与组合取舍

复跑在只复制源码及项目说明的新目录启动，用哈希相同的存档重新生成文本图、重新编译并生成点对与组序。两批图哈希、源码哈希、组序、精确距离、节点与边计数和图容量均匹配。两批分别汇总，主结果固定采用先完成的批次。

| 距离档 | 首批 A → D 的 P95（ms） | 首批 P95 加速比 | 复跑 A → D 的 P95（ms） | 复跑 P95 加速比 |
| --- | ---: | ---: | ---: | ---: |
| 短 | 0.492 → 0.885 | 0.556× | 0.537 → 1.066 | 0.504× |
| 中 | 19.779 → 10.673 | 1.853× | 19.088 → 10.741 | 1.777× |
| 长 | 28.936 → 20.740 | 1.395× | 29.192 → 20.259 | 1.441× |
| 混合 | 26.875 → 18.056 | 1.488× | 26.201 → 17.784 | 1.473× |

每次新建工作区时，中、长档可用组合方案降低延迟，短档保留单向搜索更合适。对于优先节省图内存的部署，单向 CSR 在本实验的中、长档比单向邻接表快，而且无需为双向搜索保留反向图。复用工作区后的表现见第 4.6 节。 [干净目录复跑原始记录][reraw] · [复跑汇总][resummary] · [两批审计][audit]

### 4.5 函数热点与火焰图

复用首批正式实验的图、求解源码以及短、长档各 100 个点对，比较 A/B/C/D 四组。每个条件独立启动两个进程，各采样一次。每个窗口先建图、预跑一遍本档点对，再按相同顺序反复查询至少 4 秒，最后一轮完整执行。采样窗口的执行顺序按固定种子打乱。16 个窗口共执行 65,700 次逐条校验的查询，采集 21,269 个栈样本。剖析版本使用 `-O3 -g`，正式延迟仍来自第 4.1 和 4.4 节的无采样批次。 [剖析协议与环境][profiling] · [采样驱动][profile-driver]

采样线程以 2–4 ms 的随机间隔暂停查询线程，用 `GetThreadContext` 和 `RtlVirtualUnwind` 读取用户态调用栈，随后恢复查询线程。`addr2line` 解析项目可执行文件的符号和内联帧，系统库保留模块名。实测采样约 298–303 次/秒，查询线程的 CPU 时间占墙钟时间约 93.6%–98.9%，每个窗口记录到的暂停、读取和恢复累计耗时约占 1.08%–1.24%。这些调用栈用于定位热点，样本比例受采样方法、调度和符号归属影响。 [Windows 线程上下文][wincontext] · [Windows x64 栈展开][winunwind] · [样本分类与作图源码][profile-analysis]

![短档 A/B 与长档 A/C 的用户态调用栈火焰图](figures/profile_flames.png)

图 2　每个面板按该条件的总样本数归一化。方块宽度表示包含该调用帧的样本占比，纵向表示调用深度。图中合并重复标签并省略部分 STL 转发帧，窗口级原始地址和内联符号映射可复核。 [火焰图读法][flame] · [原始栈与符号归档][profile-files]

| 距离档 | 组别 | 栈样本数 | 距离表构造 | 工作区释放 | 优先队列 | 其余 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 短 | A | 2,406 | 84.75% | 13.80% | 0.71% | 0.75% |
| 短 | B | 2,421 | 85.21% | 14.25% | 0.00% | 0.54% |
| 短 | C | 2,408 | 83.97% | 14.99% | 0.46% | 0.58% |
| 短 | D | 2,421 | 84.59% | 14.75% | 0.29% | 0.37% |
| 长 | A | 3,415 | 2.02% | 0.41% | 47.06% | 50.51% |
| 长 | B | 3,062 | 4.28% | 1.05% | 39.45% | 55.23% |
| 长 | C | 2,669 | 2.21% | 0.75% | 65.46% | 31.58% |
| 长 | D | 2,467 | 6.69% | 0.97% | 51.93% | 40.41% |

每个栈按内联符号归入一类。距离表构造含分配和写入初始值，工作区释放按 `Frontier` 析构路径归类，优先队列包含堆调整及队列自身的存储操作。表内百分比四舍五入，总计可能相差 0.01 个百分点。短档 B 的两个窗口都未采到优先队列帧，短查询仍会执行堆操作。 [逐窗口、逐分类统计][profile-summary]

**短档的热点在距离表初始化。** 四组的距离表构造占 83.97%–85.21%，其中填表本身占 82.31%–83.77%。加上工作区释放，每组至少 98.55% 的栈样本落在这两类路径。双向搜索把每次查询初始化的标签容量从约 2.02 MiB 增至 4.03 MiB。结合短档扫描边数中位数只从 72 降到 44，采样进一步说明两份全图距离表的固定开销为何会盖过少扫描 28 条边的收益。 [搜索状态源码][frontier] · [工作量与容量记录][summary]

**长档的热点移到搜索循环。** 长档 A/C 分别完成同样的 600 次查询，含 `neighbors` 帧的样本从 582 个降到 116 个。A 的热点包含从每顶点 `vector` 读取邻接区间大小，C 改为从偏移表取得边区间。优先队列占比从 47.06% 升至 65.46%，表明其在 CSR 版本的剩余热点中更突出。正式 A/C 对照逐点扫描的边数和定距点数完全相同，CSR 的 P95 仍下降 17.46%。调用栈样本支持把布局收益定位到搜索路径，具体缓存缺失次数、IPC 和访存停顿仍缺硬件事件测量。 [逐窗口、逐分类统计][profile-summary] · [首批正式汇总][summary]

### 4.6 工作区复用消融

每个工作区保留距离、32 位世代号数组和堆的底层向量。一次查询开始时递增世代号并清空堆元素，保留向量容量。顶点的世代号与当前查询一致时才读取其距离，松弛成功时同时写入距离和世代号。32 位世代号回卷后清零所有标记，再从 1 开始。正常查询的重置省去了对整图距离数组的填充。常驻世代号数组为每个搜索方向增加约 1.01 MiB，同时保留此前查询扩容后的堆缓冲区。 [工作区实现][workspace-driver]

```cpp
Distance label(Node node) const { return stamps[node] == generation ? labels[node] : infinity; }

void begin(Node source) {
    if (++generation == 0) {
        std::fill(stamps.begin(), stamps.end(), 0);
        generation = 1;
    }
    heap.clear();
    improve(source, 0);
}
```

在同一个无采样进程里，A/B/C/D 各自运行原版和复用版。沿用首批的 300 个正式点对、15 个预热点对以及五轮组序。每组的两种工作区在同一点对上相邻执行，先后顺序用固定种子随机化。一次性创建常驻工作区发生在计时外，查询内的世代更新、维护堆和后续扩容均计时。世代号回卷通过专项自检，另在 12 张小图上验证了 3,888 组复用前后的距离和搜索计数。正式点对的 12,000 条补测记录也逐项通过，距离、定距点数、扫描边数均符合对应基准。下表各格是此批配对测量的 **新建 → 复用 P95（µs）**。 [补测协议][workspace-protocol] · [补测结果][workspace-summary]

| 组别 | 短档 | 中档 | 长档 |
| --- | ---: | ---: | ---: |
| A | 514.9 → 19.3 | 19,784.0 → 19,523.2 | 30,036.3 → 30,442.2 |
| B | 884.5 → 12.3 | 12,954.4 → 11,272.5 | 25,323.5 → 24,414.2 |
| C | 514.3 → 14.8 | 15,901.6 → 16,048.9 | 23,661.4 → 23,915.5 |
| D | 897.9 → 10.8 | 10,469.7 → 10,436.3 | 20,014.4 → 20,010.4 |

短档四组全部点对的五轮中位延迟都降低，支持第 4.5 节对固定开销的定位。回看本批复用后的逐点计时，B 在 100 个短点对中有 39 个更快。在按 A 的五轮中位延迟选出的最慢 10 个点对上，B 的中位延迟全部更低。这有助于解释本批 B 的 P95 为 12.3 µs，低于 A 的 19.3 µs。长档 A/C 的 P95 小幅增加，B 小幅下降，D 接近持平。长档遍历范围较大，初始化节省相对有限，世代检查和标记也引入额外内存访问。本实验没有进一步分解这两项开销。 [逐点计时][workspace-raw] · [逐点胜率及各档分位数][workspace-summary]

### 4.7 按扫描工作量分桶

额外生成 1,500 个新点对，来源包括不同步长的有向游走和全图均匀抽样。在计时前用单向搜索获取精确距离和扫描边数，再按 A 的扫描边数分五档，各固定抽取 40 个。200 个入选样本中，有 64 个落在原正式短档和中档之间的距离空白带。随后按同一配对协议测五轮，共 8,000 条记录，均通过计数及答案核对。先对同一点对取五轮延迟中位数，再求各桶的中位加速比与胜出点对数。 [分桶样本][sweep-cohort] · [分桶统计][workspace-summary]

![短查询工作区消融和按扫描工作量分桶的加速曲线](figures/workspace_results.png)

图 3　左图是短档复用前后的 P95，纵轴为对数。右图横坐标为各桶的 A 组扫描边数中位数，纵坐标为逐点加速比的中位数，1× 表示两组用时相同。 [绘图源码][workspace-plot]

| A 扫描边数区间 | A 扫描边数中位数 | 双向加速比，逐次新建 | 双向加速比，工作区复用 | 复用下 B 较快的点对 |
| --- | ---: | ---: | ---: | ---: |
| `[10, 100)` | 41.5 | 0.517× | 0.778× | 10/40 |
| `[100, 1,000)` | 348.5 | 0.528× | 1.319× | 32/40 |
| `[1,000, 10,000)` | 2,374.5 | 0.556× | 1.704× | 38/40 |
| `[10,000, 100,000)` | 17,523.5 | 0.819× | 1.557× | 37/40 |
| `[100,000, 1,000,000)` | 441,417.5 | 1.214× | 1.267× | 32/40 |

新建工作区时，A/B 对照只在最大的工作量桶出现中位加速比大于 1。复用后，`[100, 1,000)` 桶的中位加速比为 **1.319×**，B 在 32/40 个点对上更快。中位加速比在 `[1,000, 10,000)` 桶达到本次扫描的最高值 **1.704×**，在最大桶回落到 **1.267×**。这些结果将多数点对开始受益的现象定位到更小的工作量区间。这里的扫描边数是执行基线后才知道的量，在线分流需要查询前可得的特征和额外验证。 [逐桶逐点统计][workspace-summary]

### 4.8 单配置进程内存

通过 `--only A|B|C|D` 每次独立启动进程，只创建该配置所需的正向图及反向图。每组运行五次，记录进程启动、原始边数组已载入、图构建结束和原始边数组已释放四个时点。建图增量为建图结束减去输入载入后的读数。`PrivateUsage` 是进程私有提交量，`WorkingSetSize` 是当时驻留的工作集。该实验测建图阶段，查询工作区的额外容量见第 4.6 节。下表为中位数，单位为 MiB。 [Windows 内存指标定义][memory-doc] · [四阶段原始快照][process-memory]

| 组别 | 邻接容器容量 | 建图私有提交增量 | 建图工作集增量 | 释放输入后的进程私有提交量 |
| --- | ---: | ---: | ---: | ---: |
| A | 11.649 | 15.047 | 14.512 | 16.051 |
| B | 23.298 | 30.086 | 28.984 | 31.082 |
| C | 6.607 | 6.625 | 6.613 | 7.617 |
| D | 13.214 | 13.254 | 13.230 | 14.250 |

单向 CSR 相对邻接表的容量节省为 43.28%，私有提交增量节省为 **55.97%**。容量核算与实测的差距与容器分配、对齐和分配器保留的内存有关，此实验无法逐项拆分。D 的邻接容器容量比 A 高 13.44%，在本机测得的建图私有提交增量低 11.92%。 [内存快照与重复范围][workspace-summary]

## 5. 相关工作与局限

数据是单个城市的历史静态图，输出是图上的距离值，当前导航仍需考虑转向规则、动态路况和路线本身。三个档位和工作量分桶都来自固定抽样，整体收益随实际请求比例改变。两批正式测量和补测沿用 Silent 电源方案，未单独操纵绑定核心、频率或电源方案，批间波动的原因还无法归到某一项。进程内存结果也限定于本机 Windows 分配器及建图阶段的快照。

## 6. 复现材料

在 Windows PowerShell 中进入仓库根目录。需要 Python 3.13 和可执行 C++20 的 `g++`。以下命令获取或复用固定哈希输入，在新目录保存正式测量与复算结果。

```powershell
python -X utf8 formal.py --kind first
if ($LASTEXITCODE -ne 0) { throw "正式测量失败" }
$batch = Get-ChildItem -LiteralPath results -Directory -Filter 'formal_*' |
    Sort-Object Name -Descending | Select-Object -First 1
python -X utf8 audit_formal.py $batch.FullName
```

复跑可用同一存档的本地副本，命令及已保存批次见 [README](README.md)。使用的存档哈希为 `a5703c970f993a33bd623846e0fdf2296fc833443ee1fcd3e301743d1cd7c979`。性能剖析和补测均可从归档重新复算，README 也列出了重新采集命令。 [性能剖析复现](README.md#复现性能剖析) · [补测复现](README.md#复现补充实验) · [AI 辅助记录](AI_ASSISTANCE.md)

[dimacs]: https://www.diag.uniroma1.it/~challenge9/download.shtml
[mirror]: https://graphty.app/docs/cytoscape-extensions/reference/graphs.html#datasets
[format]: https://diag.uniroma1.it/challenge9/format.shtml
[graph-loader]: route_bench.cpp#L35
[timer]: route_bench.cpp#L336
[bidirectional]: https://www.cs.princeton.edu/courses/archive/spr06/cos423/Handouts/GW05.pdf
[ch]: https://ae.iti.kit.edu/download/contract.pdf
[wincontext]: https://learn.microsoft.com/windows/win32/api/processthreadsapi/nf-processthreadsapi-getthreadcontext
[winunwind]: https://learn.microsoft.com/windows/win32/api/winnt/nf-winnt-rtlvirtualunwind
[flame]: https://www.brendangregg.com/FlameGraphs/cpuflamegraphs.html
[frontier]: route_bench.cpp#L129
[single]: route_bench.cpp#L148
[dual]: route_bench.cpp#L170
[fixture]: route_bench.cpp#L235
[csr]: route_bench.cpp#L98
[variants]: route_bench.cpp#L215
[protocol]: results/formal_20261206T150315528877+0800/protocol.json
[cohort]: results/formal_20261206T150315528877+0800/cohort.csv
[environment]: results/formal_20261206T150315528877+0800/environment_before.json
[checks]: results/formal_20261206T150315528877+0800/correctness_checks.json
[raw]: results/formal_20261206T150315528877+0800/measurements.csv
[summary]: results/formal_20261206T150315528877+0800/summary.json
[reraw]: results/formal_20261206T150515464453+0800/measurements.csv
[resummary]: results/formal_20261206T150515464453+0800/summary.json
[audit]: results/verification.json
[profiling]: results/profile_20261212T125322126183+0800/protocol.json
[profile-summary]: results/profile_20261212T125322126183+0800/summary.json
[profile-files]: results/profile_20261212T125322126183+0800/
[profile-driver]: profile_route.cpp
[profile-analysis]: analyze_profile.py
[workspace-driver]: workspace_bench.cpp
[workspace-plot]: plot_workspace.py
[workspace-protocol]: results/workspace_20261212T145035158049+0800/protocol.json
[workspace-summary]: results/workspace_20261212T145035158049+0800/summary.json
[workspace-raw]: results/workspace_20261212T145035158049+0800/workspace.csv
[sweep-cohort]: results/workspace_20261212T145035158049+0800/work_cohort.csv
[process-memory]: results/workspace_20261212T145035158049+0800/process_memory.csv
[memory-doc]: https://learn.microsoft.com/windows/win32/api/psapi/ns-psapi-process_memory_counters_ex
[uprof]: https://docs.amd.com/r/en-US/57368-uProf-user-guide/1.1.-User-Interfaces
[wpr]: https://learn.microsoft.com/en-us/windows-hardware/test/wpt/wpr-command-line-options#pmcsources
[pmu-probe]: results/workspace_20261212T145035158049+0800/pmu_probe/status.txt

## 7. AI 辅助记录
本项目采用 Codex 编写 C++ 实现和 Python 复现脚本以及可视化，辅助撰写实验报告以及README。