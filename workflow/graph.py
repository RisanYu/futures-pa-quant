from langgraph.graph import END, START, StateGraph

from .nodes import (
    WorkflowState,
    execute,
    load_data,
    long_screen,
    make_alpha_node,
    make_pa_node,
    portfolio,
    short_screen,
    sr_scan,
)


def build_graph(train_steps: int | None = None, intraday: bool = False, pa_max: int | None = None):
    """行情加载后，支撑阻力位扫描与因子信号并行计算；智能体分析后，做多与做空两个工作流并行筛选候选。

    intraday=True 时只分析少数品种并使用分钟线，适合交易时段内反复运行。
    """
    builder = StateGraph(WorkflowState)
    builder.add_node("load_data", load_data)
    builder.add_node("sr_scan", sr_scan)
    builder.add_node("alpha_signal", make_alpha_node(train_steps))
    builder.add_node("pa_analysis", make_pa_node(intraday, pa_max))
    builder.add_node("long_screen", long_screen)
    builder.add_node("short_screen", short_screen)
    builder.add_node("portfolio", portfolio)
    builder.add_node("execute", execute)

    builder.add_edge(START, "load_data")
    builder.add_edge("load_data", "sr_scan")
    builder.add_edge("load_data", "alpha_signal")
    builder.add_edge(["sr_scan", "alpha_signal"], "pa_analysis")
    builder.add_edge("pa_analysis", "long_screen")
    builder.add_edge("pa_analysis", "short_screen")
    builder.add_edge(["long_screen", "short_screen"], "portfolio")
    builder.add_edge("portfolio", "execute")
    builder.add_edge("execute", END)
    return builder.compile()
