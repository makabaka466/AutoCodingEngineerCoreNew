1.找不到claude路径

启动脚本只在进程环境变量为空时才读取新的用户配置。如果启动 ACE 的父进程保留了旧值，配置检测会显示正常，但异常 Runtime 仍使用旧路径。
此外，[claude_code.py (line 90)](D:/learning/project/AutoCodingEngineerCoreNew/src/autocoding_agent/adapters/claude_code.py:90) 把所有启动阶段的 FileNotFoundError 都翻译成“Claude Code executable was not found”，所以提示比较笼统。

解决方法：
每次启动都用用户配置刷新当前进程变量，而不是仅在变量为空时加载。
Runtime启动前验证 claude.exe 和工作目录。
错误信息分别显示“执行文件不存在”和“项目目录不存在”。
日志记录Runtime最终采用的Claude路径。

2.通过命令行调用claude，但提示词与数据库配置长度过长，超过了命令行的限制；
数据库 Schema：26,583 字符
完整系统提示词：35,483 字符
返回结构 JSON Schema：3,501 字符
最终 Claude Code 命令行：39,977 字符
Windows 上限：约 32,767 字符
超出：约 7,210 字符

查询数据：
Cmd.exe（命令提示符）：最大 8191 个字符
适用于命令行、批处理文件、环境变量展开等场景
Win32 API（CreateProcess）：最大 32,767 个字符
通过程序代码（如 C# 的 Process.Start）启动子进程时，受此限制而非 8191
Linux / macOS
受内核参数 ARG_MAX 控制，通常为 128KB（131072 字节）
可通过命令查看实际值：
getconf ARG_MAX


解决方案：
先把大提示词改为临时文件、用户消息走标准输入，彻底绕开命令行长度限制；同时收紧数据库 Schema 注入，后续按页面和相关表逐步查询，避免虽然能启动但仍浪费大量 Token。我先实现第一层可靠性修复，并加长度预检、清理和测试。



3.Glob/Grep 被 Runtime 禁用，找到了相对路径，也无法往下查找去找到文件，
数据库存的是.NET 类名/命名空间

解决方案：
将 --bare 改为 --safe-mode，恢复原生 Glob/Grep，同时隔离 Claude 自定义配置。Claude Code CLI 参考
优先根据类名、页面映射推导精确模式，例如 **/FCModelUpload.cs。
禁止 **/*、**/*.cs 等全项目扫描。
Grep 必须限制文件类型并设置 head_limit=1..100。
每轮最多执行 8 次 Glob/Grep。
搜索路径只能位于工作区或主机授权的只读目录。
越界搜索会产生 policy_blocked 审计事件并停止本轮。









