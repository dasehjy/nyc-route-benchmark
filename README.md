# NYC Route Benchmark

城市路网最短路径查询优化

这个项目用纽约历史路网评估配送距离估算和路线规划中的点到点查询。给定一对路口编号，求解器返回两点间的精确最短距离或不可达。实验在 **264,346 个顶点、733,846 条有向边**上比较单向与双向 Dijkstra、邻接表与压缩稀疏行（CSR）布局，并用调用栈采样和工作区复用消融解释收益。测量边界是单线程求解函数。 [完整实验报告](report.md) · [正式结果独立审计](results/verification.json)

## 主要结果

首批正式实验中，双向 Dijkstra + CSR 将三档等量混合负载的 **P95 从 26.875 ms 降至 18.056 ms，降低 32.81%**。干净目录复跑的混合 P95 从 26.201 ms 降至 17.784 ms。两批共 12,000 条正式计时全部通过距离校验。 [首批汇总][first-summary] · [复跑汇总][repeat-summary]

| 首批请求档位 | 单向 Dijkstra + 邻接表的 P95 | 双向 Dijkstra + CSR 的 P95 | P95 变化 |
| --- | ---: | ---: | ---: |
| 短 | 0.492 ms | 0.885 ms | 增加 79.80% |
| 中 | 19.779 ms | 10.673 ms | 降低 46.04% |
| 长 | 28.936 ms | 20.740 ms | 降低 28.33% |

![各档 P95 延迟与扫描边数](figures/formal_results.png)

短档查询的热点集中在整图距离表的构造。沿用同一批点对做配对消融后，**复用距离表和堆缓冲将四组短档 P95 从 514.3–897.9 µs 降至 10.8–19.3 µs**，距离、定距点数和扫描边数逐点一致。隔离进程中，单向 CSR 的建图私有提交增量为 **6.625 MiB**，邻接表为 **15.047 MiB**，降低 **55.97%**。 [调用栈火焰图](figures/profile_flames.png) · [工作区消融与分桶图](figures/workspace_results.png) · [补测汇总][workspace-summary]

## 对照设计

| 组别 | 搜索算法 | 邻接表示 | 存储方向 |
| --- | --- | --- | --- |
| A | 单向 Dijkstra | 邻接表 | 正向 |
| B | 双向 Dijkstra | 邻接表 | 正向和反向 |
| C | 单向 Dijkstra | CSR | 正向 |
| D | 双向 Dijkstra | CSR | 正向和反向 |

短、中、长三档各有 100 个冻结点对，每组测五轮，并核对每次返回的精确距离。A/B、C/D 衡量双向搜索对搜索量的影响。A/C、B/D 保持求解算法与邻接遍历顺序一致，用逐点相同的定距点数和扫描边数核对布局对照。正式实验的延迟计时覆盖一次求解函数调用，包含该次查询的工作区构造、搜索与释放。 [点对来源与指标定义](report.md#1-负载与性能指标) · [冻结协议][first-protocol]

## 从归档复算

在仓库根目录运行。用 Python 标准库从原始 CSV 独立复算两批正式结果。该命令无需编译器或路网输入。 [首批原始计时][first-raw] · [复跑原始计时][repeat-raw]

```powershell
python -X utf8 audit_formal.py "results/formal_20261206T150315528877+0800" "results/formal_20261206T150515464453+0800"
```

复算会检查正式点对、组序、距离、搜索计数和分位数，并输出 JSON 审计结果。

## 复现正式实验

实测环境为 x64 Windows 11、Python 3.13.5、MSYS2 UCRT64 的 GCC 16.2.0。重新测量需要将支持 C++20 的 `g++` 加入 PATH。首次运行会下载固定的纽约路网存档，也可以通过 `--source` 指定同一存档的本地副本。

```powershell
python -X utf8 formal.py --kind first
if ($LASTEXITCODE -ne 0) { throw "正式测量失败" }
$run = Get-ChildItem -LiteralPath results -Directory -Filter 'formal_*' |
    Sort-Object Name -Descending | Select-Object -First 1
python -X utf8 audit_formal.py $run.FullName
```

干净目录复跑可以只复制 `route_bench.cpp`、`formal.py`、`pilot.py` 和 `audit_formal.py`。将命令中的路径换成本地存档，新批次输出目录由脚本打印。

```powershell
python -X utf8 formal.py --kind clean_repeat --source "D:\data\road-ny.gsnp.gz"
```

## 复现性能剖析

归档的短、长档剖析包含 16 个独立时间窗口和 21,269 个用户态调用栈。已有符号映射可以直接使用，复算只需 Python。 [剖析方法](report.md#45-函数热点与火焰图) · [原始栈、符号与窗口归档][profile-batch]

```powershell
python -X utf8 analyze_profile.py "results/profile_20261212T125322126183+0800"
```

重新采样另需 GNU `addr2line` 来解析新采集的地址栈。采样命令打印新的 `results/profile_时间戳/` 目录。将该路径传给 `analyze_profile.py` 即可重建统计和符号映射。

```powershell
python -X utf8 profile_route.py "results/formal_20261206T150315528877+0800"
```

## 复现补充实验

归档包含工作区复用消融、扫描工作量分桶和单配置进程内存测量，共 20,000 条计时和 80 条内存快照。 [补充实验](report.md#46-工作区复用消融) · [协议与原始记录][workspace-batch] · [内存快照][memory-raw]

```powershell
python -X utf8 workspace_experiment.py --audit "results/workspace_20261212T145035158049+0800"
```

重新采集使用同一套 Windows 编译环境。程序打印新批次路径，可用上面的审计命令复核该目录。采样和补测命令也支持通过 `--source` 传入本地存档。

```powershell
python -X utf8 workspace_experiment.py --collect "results/formal_20261206T150315528877+0800"
```

### 重画图表

画图依赖 Matplotlib。归档图表使用 3.10.8，以下命令可从已保存数据重画。

```powershell
python -m pip install matplotlib==3.10.8
python -X utf8 plot_formal.py "results/formal_20261206T150315528877+0800" "figures/formal_results.png"
python -X utf8 analyze_profile.py "results/profile_20261212T125322126183+0800" --figure "figures/profile_flames.png"
python -X utf8 plot_workspace.py "results/workspace_20261212T145035158049+0800" "figures/workspace_results.png"
```

## 数据与适用范围

路网来自第九届 DIMACS 最短路径挑战赛的纽约距离图，实验使用 Graphty 的加权存档。存档 SHA-256 为 `a5703c970f993a33bd623846e0fdf2296fc833443ee1fcd3e301743d1cd7c979`。脚本将其转换为 DIMACS 文本图，图的哈希和测量环境随各批结果归档。 [DIMACS 数据说明](https://www.diag.uniroma1.it/~challenge9/download.shtml) · [Graphty 存档目录](https://graphty.app/docs/cytoscape-extensions/reference/graphs.html#datasets) · [图哈希与实验协议][first-protocol]

测试点对来自固定抽样，混合负载的收益会随实际请求分布变化。完整导航需要另外考虑实时路况、转向约束和路径生成。调用栈采样用于定位软件热点，本机 WPR 启动硬件事件采集时受系统策略限制。 [局限与 PMU 说明](report.md#5-相关工作与局限) · [本机探测记录][pmu-probe]

## 仓库内容

| 文件或目录 | 用途 |
| --- | --- |
| [report.md](report.md) | 实验报告、方法和结果解释 |
| [route_bench.cpp](route_bench.cpp) · [formal.py](formal.py) · [audit_formal.py](audit_formal.py) | 四组求解、正式测量与独立审计 |
| [profile_route.cpp](profile_route.cpp) · [profile_route.py](profile_route.py) · [analyze_profile.py](analyze_profile.py) | Windows 用户态采样与调用栈分析 |
| [workspace_bench.cpp](workspace_bench.cpp) · [workspace_experiment.py](workspace_experiment.py) | 工作区消融、分桶和隔离内存实验 |
| [results/](results/) · [figures/](figures/) | 冻结协议、原始记录、汇总与图表 |
| [AI_ASSISTANCE.md](AI_ASSISTANCE.md) | AI 辅助记录 |

`data/`、`build/` 和 Python 缓存由 [.gitignore](.gitignore) 排除。公开仓库的内容以本目录为根，归档结果和图表随源码一同保留。

[first-protocol]: results/formal_20261206T150315528877+0800/protocol.json
[first-summary]: results/formal_20261206T150315528877+0800/summary.json
[repeat-summary]: results/formal_20261206T150515464453+0800/summary.json
[first-raw]: results/formal_20261206T150315528877+0800/measurements.csv
[repeat-raw]: results/formal_20261206T150515464453+0800/measurements.csv
[profile-batch]: results/profile_20261212T125322126183+0800/
[workspace-batch]: results/workspace_20261212T145035158049+0800/
[workspace-summary]: results/workspace_20261212T145035158049+0800/summary.json
[memory-raw]: results/workspace_20261212T145035158049+0800/process_memory.csv
[pmu-probe]: results/workspace_20261212T145035158049+0800/pmu_probe/status.txt
