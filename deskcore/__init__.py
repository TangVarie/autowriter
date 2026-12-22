"""deskcore — 写作台内核 (TV D-041 / R-034)。

autowriter 的 Streamlit 界面停用后, 把它值钱的四个机制(分层硬约束 / 调校笔记
自动萃取 / 正负例池 / 语义查重)做成 MCP 工具, 挂到 WorkBuddy / Claude Code /
CodeBuddy。数据仍是本仓的 autowriter schema, 一行不迁。

老界面那层 st.cache_data 缓存 2026-12-22 随 Streamlit 一起删了(TV D-263), db.py 每次都真读库,
不用再赶在 import db 之前关缓存。下面这个变量现在没有代码靠它, 只有 /health 的 st_cache_disabled
回显它: 留着是为了 /health 的样子不变。
"""

import os as _os

_os.environ.setdefault("AW_DISABLE_ST_CACHE", "1")
