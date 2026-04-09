# -*- coding: utf-8 -*-
"""
serial_monitor_template.py
==========================
Python 串口数据监控与管理工具 —— 完整代码设计模板
适用于通过串口/UART与嵌入式开发板进行交互的场景。

支持目标平台: Linux、RT-Thread、Zephyr、U-Boot、自定义固件
模板来源: Claude Code（serial-monitor SKILL）
Python 版本要求: 3.10+
依赖包: pyserial>=3.5, loguru>=0.7, pyyaml>=6.0

本模板生成的工程目录结构:
    serial_monitor.py          ← 主程序入口（即本文件的 __main__ 部分）
    config.yaml                ← 串口参数与规则配置文件
    core/
        serial_port.py         ← 串口收发（异步）
        command_engine.py      ← 命令引擎（发送+期望匹配）
        data_parser.py         ← 数据解析（正则处理器）
        keyword_watcher.py     ← 关键字监控（告警规则）
        script_runner.py       ← 脚本执行器（YAML自动化脚本）
        hang_detector.py       ← 挂死检测（超时看门狗）
        log_archiver.py        ← 日志归档（按日期轮转保存）
    scripts/
        login_linux.yaml       ← 示例: Linux 自动登录脚本
        login_rtt.yaml         ← 示例: RT-Thread 登录脚本
        reboot_and_wait.yaml   ← 示例: 重启并等待启动完成
        ota_upgrade.yaml       ← 示例: 触发 OTA 升级流程
    logs/                      ← 自动创建，每次连接生成一个日志文件
"""

# ===========================================================================
# 第 0 节: 依赖导入
# ===========================================================================
from __future__ import annotations

import os
import re
import sys
import time
import queue
import signal
import threading
import argparse
import yaml
from datetime import datetime
from pathlib import Path
from dataclasses import dataclass, field
from typing import Callable, Optional, Any
from collections import deque

try:
    import serial
    import serial.tools.list_ports
except ImportError:
    print("错误: 未安装 pyserial，请执行: pip install pyserial")
    sys.exit(1)

try:
    from loguru import logger
except ImportError:
    # loguru 未安装时降级使用标准库 logging
    import logging as _logging
    class _FallbackLogger:
        def info(self, m, *a):    _logging.info(m, *a)
        def debug(self, m, *a):   _logging.debug(m, *a)
        def warning(self, m, *a): _logging.warning(m, *a)
        def error(self, m, *a):   _logging.error(m, *a)
    logger = _FallbackLogger()


# ===========================================================================
# 第 1 节: 常量与共享类型定义
# ===========================================================================

# 各操作系统的 Shell 提示符正则表达式，供 CommandEngine.expect() 使用
PROMPT_PATTERNS: dict[str, list[str]] = {
    "linux":    [r"\$\s*$", r"#\s*$", r"root@[\w\-]+.*[#$]\s*$"],
    "rtt":      [r"msh\s*>", r"finsh\s*>>"],
    "zephyr":   [r"uart:~\$\s*$"],
    "uboot":    [r"=>\s*$", r"U-Boot>\s*$", r"Hit any key"],
    "login":    [r"login:\s*$", r"Username:\s*$"],
    "password": [r"[Pp]assword:\s*$"],
    "any":      [r"\S"],   # 收到任意非空白字符即匹配
}

# 各操作系统对应的重启命令
REBOOT_CMDS: dict[str, str] = {
    "linux":  "reboot",
    "rtt":    "reboot",
    "zephyr": "kernel reboot cold",
    "uboot":  "reset",
}

# 串口校验位：可读字符串 → pyserial 常量
PARITY_MAP: dict[str, str] = {
    "N": serial.PARITY_NONE,   # 无校验
    "E": serial.PARITY_EVEN,   # 偶校验
    "O": serial.PARITY_ODD,    # 奇校验
    "M": serial.PARITY_MARK,   # 标记校验
    "S": serial.PARITY_SPACE,  # 空格校验
}

# 串口停止位：数值 → pyserial 常量
STOPBITS_MAP: dict[float, Any] = {
    1:   serial.STOPBITS_ONE,
    1.5: serial.STOPBITS_ONE_POINT_FIVE,
    2:   serial.STOPBITS_TWO,
}


# ===========================================================================
# 第 2 节: 日志归档器（LogArchiver）
# ===========================================================================

class LogArchiver:
    """
    将原始串口接收字节流和结构化事件记录持久化到磁盘。

    文件命名规则:
        原始数据文件  → logs/{端口名}_{YYYYMMDD}_{HHMMSS}.log
        事件记录文件  → logs/{端口名}_{YYYYMMDD}_{HHMMSS}.event.log

    线程安全: write_raw() 和 log_event() 均使用互斥锁保护。
    """

    def __init__(self, port: str, log_dir: str = "logs"):
        # 将端口名中的特殊字符替换为下划线，使其可用于文件名
        safe_port = re.sub(r"[/\\:*?\"<>|]", "_", port)
        self._port_tag = safe_port
        self._log_dir = Path(log_dir)
        self._log_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._session_start = datetime.now()
        self._raw_fh = None
        self._event_fh = None
        self._open_files()

    # ---- 文件管理 -------------------------------------------------------

    def _base_stem(self) -> str:
        """生成文件名基础部分: {端口名}_{时间戳}"""
        ts = self._session_start.strftime("%Y%m%d_%H%M%S")
        return f"{self._port_tag}_{ts}"

    def _open_files(self):
        """打开原始数据日志文件和事件日志文件"""
        stem = self._base_stem()
        raw_path   = self._log_dir / f"{stem}.log"
        event_path = self._log_dir / f"{stem}.event.log"
        self._raw_fh   = open(raw_path,   "ab")
        self._event_fh = open(event_path, "a", encoding="utf-8")
        logger.info(f"[日志归档] 原始日志 → {raw_path}")
        logger.info(f"[日志归档] 事件日志 → {event_path}")

    def rotate(self):
        """强制轮转日志文件（例如：每天零点或重启事件触发）"""
        with self._lock:
            self.close()
            self._session_start = datetime.now()
            self._open_files()

    def close(self):
        """关闭所有日志文件句柄"""
        with self._lock:
            if self._raw_fh:
                self._raw_fh.close()
            if self._event_fh:
                self._event_fh.close()
            self._raw_fh = None
            self._event_fh = None

    # ---- 写入接口 -------------------------------------------------------

    def write_raw(self, data: bytes):
        """将串口接收的原始字节追加写入日志文件（由 RX 回调调用）"""
        with self._lock:
            if self._raw_fh:
                self._raw_fh.write(data)
                self._raw_fh.flush()

    def log_event(self, event_type: str, detail: str):
        """
        写入一条结构化事件记录。

        格式: [ISO时间戳] [事件类型] 详细描述
        """
        ts = datetime.now().isoformat(timespec="milliseconds")
        line = f"[{ts}] [{event_type.upper():20s}] {detail}\n"
        with self._lock:
            if self._event_fh:
                self._event_fh.write(line)
                self._event_fh.flush()
        logger.info(f"[事件] {event_type}: {detail}")


# ===========================================================================
# 第 3 节: 串口端口（SerialPort）
# ===========================================================================

class SerialPort:
    """
    底层串口封装类。
    - 按用户指定参数（端口、波特率、数据位、校验位、停止位）打开串口。
    - 启动后台守护线程进行异步接收（RX）。
    - 将完整行数据通过 on_data(bytes) 回调向上传递。
    - 线程安全的 send() 发送接口。
    """

    def __init__(
        self,
        port:      str,
        baud_rate: int   = 115200,
        data_bits: int   = 8,
        parity:    str   = "N",
        stop_bits: float = 1,
        timeout:   float = 0.05,
        on_data:   Optional[Callable[[bytes], None]] = None,
        encoding:  str   = "utf-8",
        tx_delay:  float = 0.1,         # 发送命令间延迟（秒）
        bandwidth_limit: int = 100,     # 带宽限制（字节/秒）
        rtscts:    bool  = True,        # 启用硬件流控（RTS/CTS）
        dsrdtr:    bool  = False,       # 启用硬件流控（DSR/DTR）
        xonxoff:   bool  = False,       # 启用软件流控（XON/XOFF）
    ):
        self.port       = port
        self.encoding   = encoding
        self.on_data    = on_data       # 外部回调: fn(bytes) -> None
        self._tx_lock   = threading.Lock()
        self._running   = False
        self._ser: Optional[serial.Serial] = None
        self._rx_thread: Optional[threading.Thread] = None

        # 发送频率控制参数
        self.tx_delay = tx_delay
        self.bandwidth_limit = bandwidth_limit
        self.last_send_time = 0.0
        self.bytes_sent_in_window = 0.0
        self.bandwidth_window_start = time.monotonic()

        # 构建 pyserial 参数字典
        self._cfg = dict(
            port     = port,
            baudrate = baud_rate,
            bytesize = data_bits,
            parity   = PARITY_MAP.get(parity.upper(), serial.PARITY_NONE),
            stopbits = STOPBITS_MAP.get(stop_bits, serial.STOPBITS_ONE),
            timeout  = timeout,
            rtscts   = rtscts,
            dsrdtr   = dsrdtr,
            xonxoff  = xonxoff,
        )

    # ---- 连接管理 -------------------------------------------------------

    def connect(self) -> bool:
        """打开串口，成功返回 True"""
        try:
            self._ser = serial.Serial(**self._cfg)
            self._running = True
            self._rx_thread = threading.Thread(
                target=self._rx_loop,
                daemon=True,
                name=f"SerialRX-{self.port}",
            )
            self._rx_thread.start()
            # 构建流控状态信息
            flow_control = []
            if self._cfg.get('rtscts'):
                flow_control.append("RTS/CTS")
            if self._cfg.get('dsrdtr'):
                flow_control.append("DSR/DTR")
            if self._cfg.get('xonxoff'):
                flow_control.append("XON/XOFF")
            if not flow_control:
                flow_control.append("无流控")

            logger.info(
                f"[串口] 已打开: {self.port} "
                f"@ {self._cfg['baudrate']}bps "
                f"{''.join(str(v) for v in [self._cfg['bytesize'], self._cfg['parity'], self._cfg['stopbits']])} "
                f"[流控: {', '.join(flow_control)}]"
            )
            return True
        except serial.SerialException as exc:
            logger.error(f"[串口] 无法打开 {self.port}: {exc}")
            return False

    def disconnect(self):
        """停止 RX 线程并关闭串口"""
        self._running = False
        if self._ser and self._ser.is_open:
            self._ser.close()
        logger.info(f"[串口] 已关闭: {self.port}")

    def is_open(self) -> bool:
        return bool(self._ser and self._ser.is_open)

    # ---- 发送接口（TX）-------------------------------------------------

    def send(self, data: bytes) -> bool:
        """发送原始字节，线程安全（避免发送过快导致接收缓冲区溢出）"""
        with self._tx_lock:
            if not self.is_open():
                logger.warning("[串口] send() 调用时端口未打开")
                return False

            # 发送前延迟（确保命令间有足够间隔）
            current_time = time.monotonic()
            if self.last_send_time > 0:
                time_since_last_send = current_time - self.last_send_time
                if time_since_last_send < self.tx_delay:
                    sleep_time = self.tx_delay - time_since_last_send
                    logger.debug(f"[串口] 等待 {sleep_time:.3f}s 以遵守发送间隔限制")
                    time.sleep(sleep_time)

            # 分包发送（防止单包过大导致接收端缓冲区溢出）
            chunk_size = 32  # 分包大小（32-64字节，工业级标准，防止缓冲区溢出）
            total_bytes = len(data)
            sent_bytes = 0

            try:
                while sent_bytes < total_bytes:
                    chunk_end = min(sent_bytes + chunk_size, total_bytes)
                    chunk = data[sent_bytes:chunk_end]

                    logger.debug(f"[串口] 发送数据块 [{sent_bytes}-{chunk_end}/{total_bytes}]: {chunk!r}")

                    # 检查发送缓冲区状态，确保有空再发送
                    # out_waiting 返回等待发送的字节数
                    max_wait_time = 5.0  # 最大等待时间（秒）
                    wait_start = time.monotonic()
                    while self._ser.out_waiting > 0:
                        elapsed = time.monotonic() - wait_start
                        if elapsed >= max_wait_time:
                            logger.warning(f"[串口] 发送缓冲区等待超时（{max_wait_time}s），强制发送")
                            break
                        logger.debug(f"[串口] 发送缓冲区有 {self._ser.out_waiting} 字节等待发送，等待...")
                        time.sleep(0.01)

                    # 发送数据块
                    self._ser.write(chunk)
                    self._ser.flush()  # 确保数据发送到串口硬件缓冲区

                    # 等待数据完全发送到硬件（通过检查 out_waiting）
                    max_flush_time = 2.0
                    flush_start = time.monotonic()
                    while self._ser.out_waiting > 0:
                        elapsed = time.monotonic() - flush_start
                        if elapsed >= max_flush_time:
                            logger.warning(f"[串口] 刷新等待超时（{max_flush_time}s），继续")
                            break
                        time.sleep(0.001)

                    # 根据波特率计算额外安全延迟（可选，作为硬件流控的补充）
                    # 115200 波特率，每字节约 0.087 毫秒
                    chunk_send_time = len(chunk) * 8.0 / 115200 * 0.5
                    if chunk_send_time > 0:
                        logger.debug(f"[串口] 额外安全延迟 {chunk_send_time:.3f}s")
                        time.sleep(chunk_send_time)

                    sent_bytes = chunk_end

                # 更新发送时间记录
                self.last_send_time = time.monotonic()

                logger.debug(f"[串口] 成功发送 {total_bytes} 字节")
                return True
            except serial.SerialException as exc:
                logger.error(f"[串口] 发送错误: {exc}")
                return False

    def send_text(self, text: str, newline: str = "\r\n") -> bool:
        """将文本字符串编码后加换行符发送"""
        return self.send((text + newline).encode(self.encoding, errors="replace"))

    def send_bytes_raw(self, data: bytes) -> bool:
        return self.send(data)

    # ---- RX 后台接收线程 ------------------------------------------------

    def _rx_loop(self):
        """
        串口接收后台线程:
        读取可用字节 → 重组成完整行 → 调用 on_data(行字节) 回调。
        """
        buf = b""
        while self._running:
            try:
                waiting = self._ser.in_waiting
                if waiting > 0:
                    chunk = self._ser.read(waiting)
                    buf += chunk
                    # 逐行交付，不完整的行保留在缓冲区
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        line_with_nl = line + b"\n"
                        if self.on_data:
                            try:
                                self.on_data(line_with_nl)
                            except Exception as cb_exc:
                                logger.error(f"[串口] on_data 回调异常: {cb_exc}")
                else:
                    time.sleep(0.005)
            except serial.SerialException as exc:
                logger.error(f"[串口] RX 错误: {exc}")
                break


# ===========================================================================
# 第 4 节: 数据解析器（DataParser）
# ===========================================================================

@dataclass
class ParseRule:
    name:    str
    pattern: re.Pattern
    handler: Callable[[re.Match, str], None]

class DataParser:
    """
    在解码后的串口文本流上注册正则表达式处理器。
    每当某行匹配对应模式时，自动调用已注册的处理函数。

    用法示例:
        parser = DataParser()
        parser.add_handler(
            "ip_addr",
            r"inet (\\d+\\.\\d+\\.\\d+\\.\\d+)",
            lambda m, line: print(f"开发板 IP: {m.group(1)}")
        )
        # 在 RX 回调中调用:
        parser.feed(decoded_line)
    """

    def __init__(self):
        self._rules: list[ParseRule] = []

    def add_handler(
        self,
        name:    str,
        pattern: str,
        handler: Callable[[re.Match, str], None],
        flags:   int = re.IGNORECASE,
    ):
        """注册一条解析规则"""
        compiled = re.compile(pattern, flags)
        self._rules.append(ParseRule(name=name, pattern=compiled, handler=handler))
        logger.debug(f"[数据解析] 规则 '{name}' 已注册: {pattern!r}")

    def feed(self, line: str):
        """对一行解码文本运行所有规则"""
        for rule in self._rules:
            m = rule.pattern.search(line)
            if m:
                try:
                    rule.handler(m, line)
                except Exception as exc:
                    logger.error(f"[数据解析] 规则 '{rule.name}' 处理函数异常: {exc}")


# ===========================================================================
# 第 5 节: 命令引擎（CommandEngine）
# ===========================================================================

class CommandEngine:
    """
    基于 SerialPort 的高层命令交互接口。

    核心能力:
    - send(text)                   — 发送一条命令行
    - expect(patterns, timeout)    — 等待 RX 流中出现匹配正则的内容
    - send_and_expect(cmd, pats)   — 发送命令后等待期望响应（TX→Wait 组合）
    - login(user, passwd, os_type) — 执行完整登录序列
    - reboot(os_type)              — 发送重启命令并等待板子重新上线

    通过回调链方式挂入 SerialPort.on_data，
    可与 LogArchiver、KeywordWatcher 同时工作，互不干扰。
    """

    def __init__(self, serial_port: SerialPort):
        self._port = serial_port
        self._rx_queue: "queue.Queue[str]" = queue.Queue(maxsize=4096)
        # 将自身插入回调链，保留原有回调
        self._prev_callback = serial_port.on_data
        serial_port.on_data = self._on_data

    # ---- 内部 RX 拦截 ---------------------------------------------------

    def _on_data(self, data: bytes):
        # 先转发给上游回调（LogArchiver、显示器等）
        if self._prev_callback:
            try:
                self._prev_callback(data)
            except Exception as exc:
                logger.error(f"[命令引擎] 上游回调异常: {exc}")
        # 将解码文本入队，供 expect() 消费
        text = data.decode(errors="replace")
        try:
            self._rx_queue.put_nowait(text)
        except queue.Full:
            # 队满时丢弃最老的一条，防止阻塞
            try:
                self._rx_queue.get_nowait()
                self._rx_queue.put_nowait(text)
            except queue.Empty:
                pass

    # ---- 发送接口（TX）-------------------------------------------------

    def send(self, text: str, newline: str = "\r\n") -> bool:
        """发送文本命令（追加换行符）"""
        logger.debug(f"[TX发送] {text!r}")
        return self._port.send_text(text, newline)

    def send_enter(self) -> bool:
        """发送纯 CR+LF（例如唤醒命令行提示符）"""
        return self._port.send(b"\r\n")

    def send_ctrl_c(self) -> bool:
        """发送 Ctrl+C（中断当前进程）"""
        return self._port.send(b"\x03")

    def send_ctrl_d(self) -> bool:
        """发送 Ctrl+D（EOF / 注销）"""
        return self._port.send(b"\x04")

    def send_ctrl_z(self) -> bool:
        """发送 Ctrl+Z（暂停进程）"""
        return self._port.send(b"\x1a")

    # ---- 期望匹配（Expect）---------------------------------------------

    def expect(
        self,
        patterns:    list[str],
        timeout:     float = 10.0,
        accumulate:  bool  = True,
    ) -> tuple[Optional[str], str]:
        """
        等待 RX 累积文本中出现 patterns 中任意一个正则匹配。

        返回值:
            成功: (匹配的正则字符串, 已累积文本)
            超时: (None, 已累积文本)
        """
        deadline = time.monotonic() + timeout
        accumulated = ""
        compiled = [(p, re.compile(p, re.MULTILINE)) for p in patterns]

        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                chunk = self._rx_queue.get(timeout=min(0.05, remaining))
                accumulated += chunk
                for pat_str, pat_re in compiled:
                    if pat_re.search(accumulated):
                        logger.debug(f"[期望匹配] 命中: {pat_str!r}")
                        return pat_str, accumulated
            except queue.Empty:
                pass

        logger.warning(f"[期望匹配] 超时 {timeout}s，等待: {patterns}")
        return None, accumulated

    def flush_rx(self, drain_time: float = 0.2):
        """清空 RX 队列中的缓冲数据（例如发新命令前使用）"""
        deadline = time.monotonic() + drain_time
        while time.monotonic() < deadline:
            try:
                self._rx_queue.get_nowait()
            except queue.Empty:
                break

    # ---- 高层交互接口 ---------------------------------------------------

    def send_and_expect(
        self,
        cmd:             str,
        expect_patterns: list[str],
        timeout:         float = 10.0,
        newline:         str   = "\r\n",
    ) -> tuple[bool, str]:
        """
        发送命令后等待期望响应。
        返回 (是否成功, 已累积的 RX 文本)。
        """
        self.send(cmd, newline)
        matched, output = self.expect(expect_patterns, timeout)
        return matched is not None, output

    def login(
        self,
        username: str   = "root",
        password: str   = "",
        os_type:  str   = "linux",
        timeout:  float = 30.0,
    ) -> bool:
        """
        完整登录序列:
          1. 发送回车唤醒提示符
          2. 检测 login: 提示 → 发送用户名
          3. 检测 Password: 提示 → 发送密码
          4. 检测 Shell 提示符 → 登录成功
        """
        logger.info(f"[登录] 开始登录 (os={os_type}, user={username!r})")
        self.send_enter()

        # 第一步: 等待登录提示符或 Shell 提示符（可能已登录）
        matched, _ = self.expect(
            PROMPT_PATTERNS["login"]
            + PROMPT_PATTERNS.get(os_type, []),
            timeout=timeout,
        )
        if matched is None:
            logger.error("[登录] 未收到登录提示符")
            return False

        # 若直接收到 Shell 提示符，说明已处于登录状态
        shell_patterns = PROMPT_PATTERNS.get(os_type, [])
        if any(re.search(p, matched or "") for p in shell_patterns):
            logger.info("[登录] 已处于 Shell 提示符，无需登录")
            return True

        # 第二步: 发送用户名
        self.send(username)
        matched2, _ = self.expect(
            PROMPT_PATTERNS["password"]
            + PROMPT_PATTERNS.get(os_type, []),
            timeout=10.0,
        )
        if matched2 is None:
            logger.error("[登录] 发送用户名后未收到密码提示符")
            return False

        # 若收到 Shell 提示符，说明无需密码（免密登录）
        if any(re.search(p, matched2 or "") for p in shell_patterns):
            logger.info("[登录] 免密登录成功")
            return True

        # 第三步: 发送密码
        self.send(password)
        matched3, _ = self.expect(
            PROMPT_PATTERNS.get(os_type, PROMPT_PATTERNS["any"]),
            timeout=15.0,
        )
        if matched3:
            logger.info("[登录] 登录成功 —— 已检测到 Shell 提示符")
            return True
        else:
            logger.error("[登录] 发送密码后未检测到 Shell 提示符")
            return False

    def reboot(
        self,
        os_type:  str   = "linux",
        wait_up:  float = 90.0,
        username: Optional[str] = None,
        password: Optional[str] = None,
    ) -> bool:
        """
        发送重启命令，等待开发板重新上线。
        可选：重启后自动重新登录。
        """
        cmd = REBOOT_CMDS.get(os_type, "reboot")
        logger.info(f"[重启] 发送重启命令: {cmd!r}")
        self.send(cmd)

        # 等待关机/重启指示信息
        self.expect(
            [r"[Ss]hutting down", r"[Rr]estarting", r"[Rr]ebooting", r"reset"],
            timeout=15.0,
        )

        logger.info(f"[重启] 等待板子重新上线（最长 {wait_up}s）...")
        matched, _ = self.expect(
            PROMPT_PATTERNS["login"]
            + PROMPT_PATTERNS.get(os_type, []),
            timeout=wait_up,
        )
        if matched is None:
            logger.error("[重启] 板子在超时时间内未重新上线")
            return False

        logger.info("[重启] 板子已恢复上线")

        if username is not None:
            return self.login(username, password or "", os_type)
        return True

    def run_command(
        self,
        cmd:              str,
        prompt_patterns:  Optional[list[str]] = None,
        timeout:          float = 30.0,
        os_type:          str   = "linux",
    ) -> tuple[bool, str]:
        """
        执行一条 Shell 命令并等待下一个提示符出现。
        返回 (是否成功, 命令输出文本)。
        """
        patterns = prompt_patterns or PROMPT_PATTERNS.get(os_type, PROMPT_PATTERNS["any"])
        return self.send_and_expect(cmd, patterns, timeout)


# ===========================================================================
# 第 6 节: 关键字监控器（KeywordWatcher）
# ===========================================================================

@dataclass
class WatchRule:
    """单条关键字监控规则"""
    name:        str
    pattern:     re.Pattern
    action:      str                          # "log" | "reboot" | "script" | "callback"
    script_path: Optional[str]   = None
    callback:    Optional[Callable[[str, str], None]] = None
    cooldown:    float           = 60.0       # 同一规则两次触发的最短间隔（秒）
    os_type:     str             = "linux"
    # 内部状态（不参与用户配置）
    _last_triggered: float = field(default=0.0, init=False, repr=False)


class KeywordWatcher:
    """
    扫描解码后的串口 RX 行文本，匹配用户定义的关键字规则。
    命中时触发对应动作: 记录日志 / 重启 / 执行脚本 / 用户回调。

    内置规则已覆盖常见嵌入式系统崩溃特征（内核 Panic、OOM、段错误等）。
    用户可通过 add_rule() 追加自定义规则。
    """

    # 默认规则（始终启用）
    _DEFAULT_RULES: list[tuple[str, str, str]] = [
        ("kernel_panic",    r"[Kk]ernel\s+panic",                "log"),
        ("内存不足",         r"[Oo]ut\s+of\s+[Mm]emory",         "log"),
        ("段错误",           r"[Ss]egmentation\s+fault",         "log"),
        ("总线错误",         r"[Bb]us\s+[Ee]rror",               "log"),
        ("空指针解引用",      r"NULL\s+pointer\s+dereference",    "log"),
        ("看门狗复位",        r"[Ww]atchdog\s+[Rr]eset",         "log"),
        ("断言失败",         r"[Aa]ssertion.*[Ff]ailed",         "log"),
        ("uboot_hang",      r"[Hh]ang\s+detected",               "log"),
        ("zephyr_fatal",    r"FATAL\s+ERROR",                     "log"),
        # ISP 相关错误规则
        ("isp_stat_error",  r"StatisticalData_Check.*histsum.*not equal to pixelsum", "log"),
        ("isp_drop_frame",  r"ISP Module:Dev 0 isp_run drop frame", "log"),
    ]

    def __init__(
        self,
        command_engine: CommandEngine,
        script_runner:  "ScriptRunner",
        event_logger:   LogArchiver,
    ):
        self._engine   = command_engine
        self._runner   = script_runner
        self._archiver = event_logger
        self._rules: list[WatchRule] = []
        self._register_defaults()

        # 高频ISP日志检测相关
        self.isp_log_timestamps = deque(maxlen=30)  # 保存最近30条ISP日志的时间戳
        self.isp_error_patterns = [
            'StatisticalData_Check dev:0 mod:3 histsum not equal to pixelsum',
            'StatisticalData_Check dev:0 mod:4 histsum not equal to pixelsum',
            'ISP Module:Dev 0 isp_run drop frame'
        ]
        self.high_frequency_threshold = 15  # 15秒内出现10条以上认为是高频
        self.min_log_count_for_reboot = 10  # 最小日志数量触发重启
        self.last_reboot_time = 0.0  # 上次重启时间
        self.reboot_cooldown = 60.0  # 重启冷却时间（秒）

    def _register_defaults(self):
        """注册所有内置默认规则"""
        for name, pattern, action in self._DEFAULT_RULES:
            self.add_rule(name, pattern, action=action, cooldown=30.0)

    def add_rule(
        self,
        name:        str,
        pattern:     str,
        action:      str   = "log",
        script_path: Optional[str]   = None,
        callback:    Optional[Callable[[str, str], None]] = None,
        cooldown:    float = 60.0,
        os_type:     str   = "linux",
        flags:       int   = re.IGNORECASE,
    ):
        """
        注册一条关键字监控规则。

        action 可选值:
            "log"      — 仅记录事件日志
            "reboot"   — 触发开发板重启
            "script"   — 执行 YAML 脚本（需指定 script_path）
            "callback" — 调用用户回调函数 callback(规则名, 匹配行)
        """
        rule = WatchRule(
            name        = name,
            pattern     = re.compile(pattern, flags),
            action      = action,
            script_path = script_path,
            callback    = callback,
            cooldown    = cooldown,
            os_type     = os_type,
        )
        self._rules.append(rule)
        logger.debug(f"[关键字监控] 规则 '{name}': {pattern!r} → {action}")

    def feed(self, line: str):
        """
        处理每一行解码后的 RX 文本。
        对所有规则进行匹配，命中时触发（带冷却时间保护）。
        """
        now = time.monotonic()

        # 检查高频ISP日志
        self._check_isp_high_frequency_logs(line, now)

        # 检查其他规则
        for rule in self._rules:
            if rule.pattern.search(line):
                if now - rule._last_triggered < rule.cooldown:
                    continue  # 仍处于冷却期，跳过
                rule._last_triggered = now
                self._dispatch(rule, line.rstrip())

    def _check_isp_high_frequency_logs(self, line: str, now: float):
        """检查是否有高频ISP日志输出"""

        # 检查是否在冷却时间内
        if now - self.last_reboot_time < self.reboot_cooldown:
            return

        # 检查数据中是否包含ISP错误日志
        for pattern in self.isp_error_patterns:
            if pattern in line:
                self.isp_log_timestamps.append(now)
                break

        # 检查是否达到高频条件
        if len(self.isp_log_timestamps) >= self.min_log_count_for_reboot:
            # 检查这些日志是否在指定时间窗口内
            oldest_time = self.isp_log_timestamps[0]
            time_window = now - oldest_time

            if time_window < self.high_frequency_threshold:
                logger.error(
                    f"检测到高频ISP日志输出（{len(self.isp_log_timestamps)}条在{time_window:.1f}秒内），"
                    "正在发送重启命令..."
                )
                self._send_reboot_sequence()
                self.last_reboot_time = now
                self.isp_log_timestamps.clear()  # 清空日志记录

    def _send_reboot_sequence(self):
        """发送重启序列：两次回车 + reboot命令"""
        try:
            logger.info("发送第一次回车")
            self._engine.send_enter()
            time.sleep(0.5)

            logger.info("发送第二次回车")
            self._engine.send_enter()
            time.sleep(0.5)

            logger.info("发送reboot命令")
            self._engine.send("reboot")
        except Exception as e:
            logger.error(f"发送重启序列失败: {e}")

    def _dispatch(self, rule: WatchRule, matched_line: str):
        logger.warning(
            f"[关键字监控] ⚠ 规则 '{rule.name}' 触发: {matched_line!r}"
        )
        self._archiver.log_event(
            f"KW_{rule.name}",
            matched_line,
        )

        if rule.action == "reboot":
            logger.info(f"[关键字监控] 规则 '{rule.name}' 触发自动重启")
            self._engine.reboot(os_type=rule.os_type)

        elif rule.action == "script" and rule.script_path:
            logger.info(f"[关键字监控] 执行脚本: {rule.script_path}")
            self._runner.run_script(rule.script_path)

        elif rule.action == "callback" and rule.callback:
            try:
                rule.callback(rule.name, matched_line)
            except Exception as exc:
                logger.error(f"[关键字监控] 规则 '{rule.name}' 回调异常: {exc}")

        # action == "log" 时：上方的 log_event 调用已完成记录


# ===========================================================================
# 第 7 节: 脚本执行器（ScriptRunner）
# ===========================================================================

class ScriptRunner:
    """
    按步骤执行 YAML 定义的自动化交互脚本。

    支持的步骤动作（action 字段）:
        send             — 发送文本命令
        send_enter       — 发送纯 CR+LF
        send_ctrl_c      — 发送中断信号
        expect           — 等待 RX 中出现期望正则
        send_and_expect  — 发送命令后等待期望响应
        login            — 执行完整登录序列
        reboot           — 重启开发板并等待恢复
        run_command      — 执行命令并等待提示符
        sleep            — 暂停 N 秒
        log              — 写入事件日志
        rotate_log       — 强制轮转日志文件
    """

    def __init__(self, command_engine: CommandEngine, archiver: LogArchiver):
        self._engine   = command_engine
        self._archiver = archiver

    def run_script(self, script_path: str, variables: Optional[dict] = None) -> bool:
        """
        执行一个 YAML 脚本文件。

        可选参数 variables 用于简单变量替换:
        脚本文本字段中的 ${变量名} 会被 variables["变量名"] 的值替换。
        """
        path = Path(script_path)
        if not path.exists():
            logger.error(f"[脚本执行] 脚本文件不存在: {script_path}")
            return False

        with open(path, "r", encoding="utf-8") as fh:
            script = yaml.safe_load(fh)

        name  = script.get("name", path.stem)
        steps = script.get("steps", [])
        vars_ = {**(script.get("variables", {})), **(variables or {})}

        logger.info(f"[脚本执行] 开始执行 '{name}'（共 {len(steps)} 步）")
        self._archiver.log_event("SCRIPT_START", name)

        for idx, step in enumerate(steps, start=1):
            action = step.get("action", "")
            logger.debug(f"[脚本执行] 步骤 {idx}/{len(steps)}: {action}")

            success = self._execute_step(step, action, vars_, name)
            if not success:
                abort = step.get("abort_on_fail", True)
                if abort:
                    logger.error(f"[脚本执行] '{name}' 在第 {idx} 步中止")
                    self._archiver.log_event("SCRIPT_ABORT", f"{name} 第{idx}步失败: {action}")
                    return False

        logger.info(f"[脚本执行] '{name}' 执行完成 ✓")
        self._archiver.log_event("SCRIPT_DONE", name)
        return True

    def _sub(self, text: str, variables: dict) -> str:
        """对文本中的 ${VAR} 占位符进行变量替换"""
        for k, v in variables.items():
            text = text.replace(f"${{{k}}}", str(v))
        return text

    def _execute_step(self, step: dict, action: str, vars_: dict, script_name: str) -> bool:
        """执行单个步骤，失败时返回 False"""

        def txt(key: str, default: str = "") -> str:
            return self._sub(step.get(key, default), vars_)

        if action == "send":
            newline = step.get("newline", "\r\n")
            self._engine.send(txt("text"), newline)
            return True

        elif action == "send_enter":
            self._engine.send_enter()
            return True

        elif action == "send_ctrl_c":
            self._engine.send_ctrl_c()
            return True

        elif action == "send_ctrl_d":
            self._engine.send_ctrl_d()
            return True

        elif action == "expect":
            patterns = step.get("patterns", [])
            timeout  = float(step.get("timeout", 10.0))
            matched, _ = self._engine.expect(patterns, timeout)
            return matched is not None

        elif action == "send_and_expect":
            patterns = step.get("patterns", [])
            timeout  = float(step.get("timeout", 10.0))
            ok, _    = self._engine.send_and_expect(txt("text"), patterns, timeout)
            return ok

        elif action == "login":
            return self._engine.login(
                username = txt("username", "root"),
                password = txt("password", ""),
                os_type  = step.get("os_type", "linux"),
                timeout  = float(step.get("timeout", 30.0)),
            )

        elif action == "reboot":
            return self._engine.reboot(
                os_type  = step.get("os_type", "linux"),
                wait_up  = float(step.get("wait_up", 90.0)),
                username = step.get("username"),
                password = step.get("password"),
            )

        elif action == "run_command":
            os_type = step.get("os_type", "linux")
            ok, out = self._engine.run_command(
                cmd     = txt("text"),
                timeout = float(step.get("timeout", 30.0)),
                os_type = os_type,
            )
            # 可选：检查命令输出中是否包含期望子字符串
            expected = step.get("expect_output")
            if expected and expected not in out:
                logger.warning(
                    f"[脚本执行] run_command: 输出中未找到期望内容 {expected!r}"
                )
                return False
            return ok

        elif action == "sleep":
            seconds = float(step.get("seconds", 1.0))
            time.sleep(seconds)
            return True

        elif action == "log":
            message = txt("message")
            logger.info(f"[脚本:{script_name}] {message}")
            self._archiver.log_event("SCRIPT_LOG", message)
            return True

        elif action == "rotate_log":
            self._archiver.rotate()
            return True

        else:
            logger.warning(f"[脚本执行] 未知动作: {action!r}")
            return True  # 未知动作默认不中止脚本


# ===========================================================================
# 第 8 节: 挂死检测器（HangDetector）
# ===========================================================================

class HangDetector:
    """
    看门狗定时器：若在 timeout 秒内未收到任何串口数据，
    则判断开发板已挂死/无响应，并触发 on_hang 回调。

    使用方法:
      - 在 RX 回调中每次收到数据时调用 heartbeat()
      - 调用 start() 启动看门狗后台线程
      - 程序退出前调用 stop() 清理资源
    """

    def __init__(
        self,
        timeout:    float = 30.0,
        on_hang:    Optional[Callable[[], None]] = None,
        on_recover: Optional[Callable[[], None]] = None,
    ):
        self.timeout    = timeout
        self.on_hang    = on_hang       # 检测到挂死时的回调
        self.on_recover = on_recover    # 从挂死状态恢复时的回调
        self._last_rx   = time.monotonic()
        self._running   = False
        self._hung      = False
        self._thread: Optional[threading.Thread] = None

    def heartbeat(self):
        """每次收到串口数据时调用，用于喂狗"""
        was_hung = self._hung
        self._last_rx = time.monotonic()
        if was_hung:
            self._hung = False
            logger.info("[挂死检测] 开发板已从挂死状态恢复")
            if self.on_recover:
                self.on_recover()

    def start(self):
        """启动看门狗后台线程"""
        self._running = True
        self._thread = threading.Thread(
            target=self._watchdog_loop, daemon=True, name="HangDetector"
        )
        self._thread.start()
        logger.info(f"[挂死检测] 看门狗已启动（超时阈值={self.timeout}s）")

    def stop(self):
        """停止看门狗"""
        self._running = False

    def _watchdog_loop(self):
        """看门狗主循环：每秒检查一次距上次收到数据的时间"""
        while self._running:
            time.sleep(1.0)
            elapsed = time.monotonic() - self._last_rx
            if elapsed >= self.timeout and not self._hung:
                self._hung = True
                logger.error(
                    f"[挂死检测] ⚠ 已 {elapsed:.1f}s 未收到串口数据 —— 开发板可能已挂死"
                )
                if self.on_hang:
                    try:
                        self.on_hang()
                    except Exception as exc:
                        logger.error(f"[挂死检测] on_hang 回调异常: {exc}")


# ===========================================================================
# 第 9 节: 串口监控器编排器（SerialMonitor）
# ===========================================================================

class SerialMonitor:
    """
    顶层编排器，将所有组件装配在一起。

    用法示例:
        monitor = SerialMonitor.from_config("config.yaml")
        monitor.start()
        # ... 持续运行直到 Ctrl+C ...
        monitor.stop()
    """

    def __init__(
        self,
        port_cfg:       dict,
        log_dir:        str   = "logs",
        os_type:        str   = "linux",
        username:       str   = "root",
        password:       str   = "",
        hang_timeout:   float = 30.0,
        keyword_rules:  Optional[list[dict]] = None,
        startup_script: Optional[str] = None,
    ):
        self._os_type        = os_type
        self._username       = username
        self._password       = password
        self._startup_script = startup_script

        # 按依赖顺序初始化各组件
        self.archiver      = LogArchiver(port_cfg["port"], log_dir)
        self.port          = SerialPort(**port_cfg, on_data=self._on_rx_data)
        self.engine        = CommandEngine(self.port)
        self.parser        = DataParser()
        self.runner        = ScriptRunner(self.engine, self.archiver)
        self.watcher       = KeywordWatcher(self.engine, self.runner, self.archiver)
        self.hang_detector = HangDetector(
            timeout    = hang_timeout,
            on_hang    = self._on_hang,
            on_recover = lambda: self.archiver.log_event("HANG_RECOVER", "开发板已恢复"),
        )

        # 注册配置文件中的关键字规则
        for rule in (keyword_rules or []):
            self.watcher.add_rule(**rule)

        logger.info("[串口监控] 所有组件初始化完成")

    @classmethod
    def from_config(cls, config_path: str) -> "SerialMonitor":
        """工厂方法：从 YAML 配置文件构建 SerialMonitor 实例"""
        with open(config_path, "r", encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh)

        s = cfg["serial"]
        port_cfg = dict(
            port      = s["port"],
            baud_rate = int(s.get("baud_rate", 115200)),
            data_bits = int(s.get("data_bits", 8)),
            parity    = str(s.get("parity", "N")),
            stop_bits = float(s.get("stop_bits", 1)),
            tx_delay  = float(s.get("tx_delay", 0.1)),
            rtscts    = bool(s.get("rtscts", True)),
            dsrdtr    = bool(s.get("dsrdtr", False)),
            xonxoff   = bool(s.get("xonxoff", False)),
        )
        target   = cfg.get("target", {})
        logging_ = cfg.get("logging", {})

        return cls(
            port_cfg       = port_cfg,
            log_dir        = logging_.get("log_dir", "logs"),
            os_type        = target.get("os_type", "linux"),
            username       = target.get("username", "root"),
            password       = target.get("password", ""),
            hang_timeout   = float(target.get("hang_timeout", 30)),
            keyword_rules  = cfg.get("keyword_rules", []),
            startup_script = cfg.get("startup_script"),
        )

    # ---- RX 数据处理流水线 ----------------------------------------------

    def _on_rx_data(self, data: bytes):
        """
        中央 RX 数据流水线（由 SerialPort 的 RX 线程调用）:
          1. 归档原始字节到日志文件
          2. 解码并输出到控制台（实时显示）
          3. 喂给关键字监控器
          4. 喂给数据解析器
          5. 喂给挂死检测看门狗
        """
        self.archiver.write_raw(data)
        text = data.decode(errors="replace")
        # 实时控制台显示（数据中已含 \n，不再额外添加换行）
        print(text, end="", flush=True)
        self.watcher.feed(text)
        self.parser.feed(text)
        self.hang_detector.heartbeat()

    def _on_hang(self):
        self.archiver.log_event("HANG_DETECTED", "超时内未收到串口数据，判定为挂死")

    # ---- 生命周期管理 ---------------------------------------------------

    def start(self) -> bool:
        """打开串口、启动看门狗、执行启动脚本（如已配置）"""
        if not self.port.connect():
            return False
        self.hang_detector.start()
        logger.info("[串口监控] 已启动。按 Ctrl+C 可停止。")
        if self._startup_script:
            logger.info(f"[串口监控] 执行启动脚本: {self._startup_script}")
            self.runner.run_script(self._startup_script)
        return True

    def stop(self):
        """优雅停机：停止所有组件"""
        logger.info("[串口监控] 正在停止...")
        self.hang_detector.stop()
        self.port.disconnect()
        self.archiver.close()

    def wait_forever(self):
        """阻塞主线程，直到收到 SIGINT 或 SIGTERM"""
        stop_event = threading.Event()

        def _handler(sig, frame):
            logger.info(f"\n[串口监控] 收到信号 {sig}，正在退出")
            stop_event.set()

        signal.signal(signal.SIGINT,  _handler)
        signal.signal(signal.SIGTERM, _handler)

        stop_event.wait()
        self.stop()


# ===========================================================================
# 第 10 节: 命令行入口
# ===========================================================================

def build_default_config(path: str = "config.yaml"):
    """若配置文件不存在，生成默认的 config.yaml"""
    if Path(path).exists():
        return
    default = {
        "serial": {
            "port":      "COM3",
            "baud_rate": 115200,
            "data_bits": 8,
            "parity":    "N",
            "stop_bits": 1,
        },
        "logging": {
            "log_dir":       "logs",
            "console_level": "INFO",
        },
        "target": {
            "os_type":      "linux",
            "username":     "root",
            "password":     "",
            "hang_timeout": 30,
        },
        "keyword_rules": [
            {"name": "error关键字",  "pattern": "\\berror\\b",  "action": "log",    "cooldown": 5},
            {"name": "fail关键字",   "pattern": "\\bfail\\b",   "action": "log",    "cooldown": 5},
            {"name": "内核panic",    "pattern": "Kernel panic", "action": "reboot", "cooldown": 120},
        ],
        "startup_script": None,
    }
    with open(path, "w", encoding="utf-8") as fh:
        yaml.dump(default, fh, default_flow_style=False, allow_unicode=True)
    print(f"[配置] 默认配置文件已生成: {path}")


def list_ports():
    """列出系统中所有可用串口"""
    ports = serial.tools.list_ports.comports()
    if not ports:
        print("未发现可用串口。")
        return
    print("\n可用串口列表:")
    for p in sorted(ports):
        print(f"  {p.device:20s}  {p.description}")
    print()


def cli_main():
    parser = argparse.ArgumentParser(
        description="嵌入式串口监控工具 —— Python CLI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
使用示例:
  python serial_monitor.py --list-ports
  python serial_monitor.py --port COM3 --baud 115200
  python serial_monitor.py --config config.yaml
  python serial_monitor.py --port /dev/ttyUSB0 --baud 9600 --os rtt
        """,
    )
    parser.add_argument("--config",      default="config.yaml",  help="配置文件路径（YAML）")
    parser.add_argument("--port",                                 help="串口号（覆盖配置文件）")
    parser.add_argument("--baud",        type=int,               help="波特率（覆盖配置文件）")
    parser.add_argument("--os",          dest="os_type",         help="目标 OS: linux|rtt|zephyr|uboot")
    parser.add_argument("--log-dir",     default=None,           help="日志输出目录")
    parser.add_argument("--list-ports",  action="store_true",    help="列出所有可用串口后退出")
    parser.add_argument("--init-config", action="store_true",    help="生成默认 config.yaml 后退出")
    parser.add_argument("--script",                              help="连接后立即执行指定 YAML 脚本")
    parser.add_argument("--debug",       action="store_true",    help="启用 DEBUG 级别日志输出")
    args = parser.parse_args()

    # 配置 loguru 日志格式
    log_level = "DEBUG" if args.debug else "INFO"
    logger.remove()
    logger.add(
        sys.stderr, level=log_level, colorize=True,
        format="<green>{time:HH:mm:ss}</green> | <level>{level:8}</level> | {message}"
    )

    if args.list_ports:
        list_ports()
        return

    if args.init_config:
        build_default_config(args.config)
        return

    # 配置文件不存在时自动生成默认配置
    if not Path(args.config).exists():
        logger.warning(f"配置文件不存在: {args.config}，正在生成默认配置...")
        build_default_config(args.config)

    # 从配置文件构建监控器，CLI 参数可覆盖对应项
    monitor = SerialMonitor.from_config(args.config)

    if args.port:
        monitor.port._cfg["port"] = args.port
        monitor.port.port = args.port
    if args.baud:
        monitor.port._cfg["baudrate"] = args.baud
    if args.os_type:
        monitor._os_type = args.os_type
    if args.log_dir:
        monitor.archiver = LogArchiver(monitor.port.port, args.log_dir)
    if args.script:
        monitor._startup_script = args.script

    if not monitor.start():
        logger.error("串口监控器启动失败")
        sys.exit(1)

    monitor.wait_forever()


if __name__ == "__main__":
    cli_main()


# ===========================================================================
# 第 11 节: 扩展用法示例（注释形式）
# ===========================================================================

# ---- 扩展 A: 自定义数据解析规则（提取开发板 IP 地址）-----------------
#
#   monitor.parser.add_handler(
#       "board_ip",
#       r"inet\s+(\d+\.\d+\.\d+\.\d+)",
#       lambda m, line: print(f"\n>>> 检测到开发板 IP: {m.group(1)}")
#   )
#
# ---- 扩展 B: 自定义关键字规则（使用回调函数）--------------------------
#
#   def on_ota_trigger(rule_name: str, line: str):
#       print(f"[OTA] 规则 '{rule_name}' 触发，匹配行: {line}")
#       monitor.runner.run_script("scripts/ota_upgrade.yaml")
#
#   monitor.watcher.add_rule(
#       name="ota_request",
#       pattern=r"OTA_UPGRADE_REQUEST",
#       action="callback",
#       callback=on_ota_trigger,
#       cooldown=300,
#   )
#
# ---- 扩展 C: 交互式命令行（用于调试测试）-------------------------------
#
#   def interactive_shell():
#       print("输入命令发送给开发板。输入 'exit' 退出。")
#       while True:
#           cmd = input(">> ")
#           if cmd.lower() == "exit":
#               break
#           monitor.engine.send(cmd)
#
#   threading.Thread(target=interactive_shell, daemon=True).start()
#
# ---- 扩展 D: XMODEM 文件传输（需安装 xmodem 包）-----------------------
#
#   # pip install xmodem
#   from xmodem import XMODEM
#   def _getc(size, timeout=1):
#       return monitor.port._ser.read(size) or None
#   def _putc(data, timeout=1):
#       monitor.port.send(data); return len(data)
#   modem = XMODEM(_getc, _putc)
#   with open("firmware.bin", "rb") as f:
#       modem.send(f)
#
# ---- 扩展 E: Web 实时看板（需安装 flask 和 flask-socketio）-----------
#
#   # pip install flask flask-socketio
#   # 在 _on_rx_data() 中追加: socketio.emit("rx", text)
#   # 前端通过 WebSocket 实时接收并展示串口数据流
