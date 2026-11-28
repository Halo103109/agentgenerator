"""随包拷入的小型公共节点库。

由 agentgenerator 编译器原样 vendor 到每个生成包的 ``agent/runtime_lib/`` 下，
只依赖标准库与公共库（httpx、langgraph），绝不 import agentgenerator。
"""
RUNTIME_LIB_VERSION = "0.1.0"
