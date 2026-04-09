
import time
from loguru import logger
import re
from typing import Optional
from collections import deque


class StateDetector:
    """设备状态检测器"""

    STATE_STARTUP = 1      # 启动和升级等待模式
    STATE_RTT = 2          # RTT操作系统
    STATE_LINUX_LOGIN = 3  # Linux待登录状态
    STATE_LINUX_LOGGED_IN = 4  # Linux已登录状态
    STATE_USB_OTA = 5      # USB OTA升级模式

    @staticmethod
    def state_to_str(state: int) -> str:
        """将状态转换为字符串"""
        state_map = {
            StateDetector.STATE_STARTUP: "启动和升级等待模式",
            StateDetector.STATE_RTT: "RTT操作系统",
            StateDetector.STATE_LINUX_LOGIN: "Linux待登录状态",
            StateDetector.STATE_LINUX_LOGGED_IN: "Linux已登录状态",
            StateDetector.STATE_USB_OTA: "USB OTA升级模式"
        }
        return state_map.get(state, "未知状态")

    def __init__(self, command_engine, normal_data_threshold: int = 3000, overflow_threshold: int = 15):
        """
        初始化状态检测器

        参数:
            command_engine: 命令引擎实例
            normal_data_threshold: 正常情况下检测时间内的期望数据量（字符）
            overflow_threshold: 数据量超过正常阈值的倍数时触发重启
        """
        self.command_engine = command_engine
        self.accumulated_output = deque(maxlen=500)  # 保存最近500行
        self.normal_data_threshold = normal_data_threshold  # 正常数据量阈值（字符）
        self.overflow_threshold = overflow_threshold  # 数据量倍数阈值

        # ISP高频日志检测相关
        self.isp_log_timestamps = deque(maxlen=30)  # 保存最近30条ISP日志的时间戳
        self.isp_error_patterns = [
            'StatisticalData_Check dev:0 mod:3 histsum not equal to pixelsum',
            'StatisticalData_Check dev:0 mod:4 histsum not equal to pixelsum',
            'ISP Module:Dev 0 isp_run drop frame'
        ]
        self.high_frequency_threshold = 15  # 15秒内出现10条以上认为是高频
        self.min_log_count_for_reboot = 10  # 最小日志数量触发重启
        self.last_reboot_time = 0  # 上次重启时间
        self.reboot_cooldown = 60  # 重启冷却时间（秒）

        self._install_data_capture()

    def _install_data_capture(self):
        """安装数据捕获，拦截串口输出"""
        self._original_callback = self.command_engine._port.on_data

        def capture_callback(data: bytes):
            """捕获并保存所有串口数据"""
            try:
                text = data.decode('utf-8', errors='ignore')
                if text.strip():
                    lines = text.splitlines()
                    for line in lines:
                        if line.strip():
                            self.accumulated_output.append(line)
                            # 检查ISP高频日志
                            self._check_isp_high_frequency_logs(line)
            except:
                pass

            # 调用原始回调
            if self._original_callback:
                self._original_callback(data)

        self.command_engine._port.on_data = capture_callback

    def _check_isp_high_frequency_logs(self, line):
        """检查是否有高频ISP日志输出"""
        current_time = time.time()

        # 检查是否在冷却时间内
        if current_time - self.last_reboot_time < self.reboot_cooldown:
            return

        # 检查数据中是否包含ISP错误日志
        for pattern in self.isp_error_patterns:
            if pattern in line:
                self.isp_log_timestamps.append(current_time)
                break

        # 检查是否达到高频条件
        if len(self.isp_log_timestamps) >= self.min_log_count_for_reboot:
            # 检查这些日志是否在指定时间窗口内
            oldest_time = self.isp_log_timestamps[0]
            time_window = current_time - oldest_time

            if time_window < self.high_frequency_threshold:
                logger.error(f"检测到高频ISP日志输出（{len(self.isp_log_timestamps)}条在{time_window:.1f}秒内），正在发送重启命令...")
                self._send_reboot_sequence()
                self.last_reboot_time = current_time
                self.isp_log_timestamps.clear()  # 清空日志记录

    def _send_reboot_sequence(self):
        """发送重启序列：两次回车 + reboot命令"""
        try:
            logger.info("发送第一次回车")
            self.command_engine.send_enter()
            time.sleep(0.5)

            logger.info("发送第二次回车")
            self.command_engine.send_enter()
            time.sleep(0.5)

            logger.info("发送reboot命令")
            self.command_engine.send("reboot")
            self.command_engine.send_enter()
        except Exception as e:
            logger.error(f"发送重启序列失败: {e}")

    def _get_accumulated_text(self) -> str:
        """获取累积的输出文本"""
        return "\n".join(self.accumulated_output)

    def detect_state(self, output: str) -> Optional[int]:
        """根据输出检测状态"""
        output = output.strip()
        logger.debug(f"检测状态: 输出内容长度={len(output)}")
        if output:
            logger.debug(f"输出前200字符: {repr(output[:200])}")

        # 状态2：RTT操作系统（msh />）
        if "msh" in output:
            logger.debug("匹配状态2：RTT操作系统")
            return self.STATE_RTT

        # 状态5：USB OTA升级模式
        if ("BL1: v" in output and "usb" in output):
            logger.debug("匹配状态5：USB OTA升级模式")
            return self.STATE_USB_OTA

        # 状态4：Linux已登录（root@acme）
        if re.search(r"root@acme.*[#$]|#\s*$|\$\s*$", output, re.MULTILINE):
            logger.debug("匹配状态4：Linux已登录")
            return self.STATE_LINUX_LOGGED_IN

        # 状态3：Linux待登录（acme login:）
        if re.search(r"acme login:", output):
            logger.debug("匹配状态3：Linux待登录")
            return self.STATE_LINUX_LOGIN

        # 状态1：启动和升级等待模式（显示菜单）
        if ("please input strap pin binary" in output or
            "input 00010100010" in output):
            logger.debug("匹配状态1：启动和升级等待模式")
            return self.STATE_STARTUP

        logger.debug("未匹配到任何状态")
        return None

    def detect_current_state(self, timeout: int = 10) -> Optional[int]:
        """获取当前设备状态"""
        logger.info("正在检测设备状态...")

        # 清空历史累积
        self.accumulated_output.clear()

        # 发送回车唤醒设备
        logger.debug("发送第一次回车")
        self.command_engine.send_enter()
        time.sleep(1)

        # 再次发送回车以确保获得输出
        logger.debug("发送第二次回车")
        self.command_engine.send_enter()

        # 等待收集数据
        logger.info(f"等待 {timeout} 秒收集设备响应...")

        start_time = time.time()
        detected_state = None

        while time.time() - start_time < timeout:
            # 检查当前累积的输出
            current_text = self._get_accumulated_text()

            # 尝试检测状态
            detected_state = self.detect_state(current_text)

            if detected_state is not None:
                logger.info(f"检测到设备状态: {self.state_to_str(detected_state)}")
                return detected_state

            # 继续等待
            time.sleep(0.5)

        # 最后检查一次
        current_text = self._get_accumulated_text()
        if current_text.strip():
            data_length = len(current_text)
            logger.warning(f"无法确定设备状态，但收到了 {data_length} 字符的数据")

            # 检查数据量是否异常过大
            if data_length > self.normal_data_threshold * self.overflow_threshold:
                logger.error(
                    f"数据量异常过大：{data_length} 字符（正常最大值: {self.normal_data_threshold} 字符）"
                )
                logger.error("数据量超过15倍正常水平，设备可能已失控，正在自动重启...")

                # 无条件发起重启
                try:
                    logger.info("发送重启命令...")
                    self.command_engine.send("reboot")
                    self.command_engine.send_enter()

                    # 等待重启信息
                    logger.info("等待设备重启...")
                    matched, reboot_output = self.command_engine.expect(
                        ["[Ss]hutting down", "[Rr]estarting", "[Rr]ebooting", "WDT reboot"],
                        timeout=60
                    )

                    if matched:
                        logger.info("设备正在重启")
                        # 重启后无需立即返回，直接返回失败
                        return None
                    else:
                        logger.warning("未收到明确的重启响应，但已发送重启命令")
                        return None

                except Exception as e:
                    logger.error(f"自动重启失败: {e}")

            logger.debug(f"收到的完整数据: {repr(current_text)}")

            # 尝试从最后几行检测
            lines = list(self.accumulated_output)
            if lines:
                last_lines = "\n".join(lines[-20:])
                logger.debug(f"最后20行: {repr(last_lines)}")
                detected_state = self.detect_state(last_lines)
                if detected_state:
                    logger.info(f"从最后几行检测到设备状态: {self.state_to_str(detected_state)}")
                    return detected_state
        else:
            logger.error("未收到设备响应")

        return None

    def lead_to_startup_mode(self, current_state: int) -> bool:
        """引导设备进入启动和升级等待模式"""
        logger.info(f"当前状态: {self.state_to_str(current_state)}, 正在引导到启动和升级等待模式...")

        if current_state == self.STATE_STARTUP:
            logger.info("设备已处于启动和升级等待模式")
            return True

        if current_state == self.STATE_LINUX_LOGGED_IN:
            # 发送reboot命令
            logger.info("发送reboot命令")
            self.command_engine.send("reboot")

            # 等待设备重启信息
            logger.info("等待设备重启信息...")
            matched, output = self.command_engine.expect(
                ["[Ss]hutting down", "[Rr]estarting", "[Rr]ebooting", "WDT reboot"],
                timeout=60
            )

            if matched:
                logger.info("检测到设备重启信息，继续等待启动菜单...")
                # 现在等待启动菜单
                matched2, output2 = self.command_engine.expect(
                    ["please input strap pin binary"],
                    timeout=120
                )
                if matched2:
                    logger.info("成功进入启动和升级等待模式")
                    return True

            logger.warning("未检测到设备启动菜单")
            return False

        elif current_state == self.STATE_LINUX_LOGIN:
            # 尝试登录然后重启
            logger.info("尝试登录Linux系统")
            self.command_engine.send("root")
            self.command_engine.send_enter()
            # 密码为空，发送回车
            time.sleep(2)
            self.command_engine.send_enter()

            # 等待登录成功
            matched, output = self.command_engine.expect(
                [r"root@acme.*[#$]", r"#\s*$", r"\$\s*$", "please input strap pin binary"],
                timeout=30
            )

            if "please input strap pin binary" in output:
                logger.info("成功进入启动和升级等待模式")
                return True

            if ("root@acme" in output or r"#\s*$" in output):
                logger.info("登录成功，发送reboot命令")
                self.command_engine.send("reboot")

                # 等待设备重启信息
                logger.info("等待设备重启信息...")
                matched, output = self.command_engine.expect(
                    ["[Ss]hutting down", "[Rr]estarting", "[Rr]ebooting"],
                    timeout=60
                )

                if matched:
                    logger.info("检测到设备重启信息，继续等待启动菜单...")
                    # 现在等待启动菜单
                    matched2, output2 = self.command_engine.expect(
                        ["please input strap pin binary"],
                        timeout=120
                    )
                    if matched2:
                        logger.info("成功进入启动和升级等待模式")
                        return True

                logger.warning("未检测到设备启动菜单")
                return False

        elif current_state == self.STATE_RTT:
            logger.info("发送reboot命令")
            self.command_engine.send("reboot")

            # 等待设备重启信息
            logger.info("等待设备重启信息...")
            matched, output = self.command_engine.expect(
                ["[Ss]hutting down", "[Rr]estarting", "[Rr]ebooting", "WDT reboot"],
                timeout=60
            )

            if matched:
                logger.info("检测到设备重启信息，继续等待启动菜单...")
                # 现在等待启动菜单
                matched2, output2 = self.command_engine.expect(
                    ["please input strap pin binary"],
                    timeout=120
                )
                if matched2:
                    logger.info("成功进入启动和升级等待模式")
                    return True

            logger.warning("未检测到设备启动菜单")
            return False

        logger.warning("无法引导设备进入启动和升级等待模式")
        return False

    def enter_usb_ota_mode(self) -> bool:
        """从启动和升级等待模式进入USB OTA升级模式"""
        logger.info("正在进入USB OTA升级模式...")

        # 发送USB OTA升级命令
        ota_cmd = "00100000010"
        logger.info(f"发送命令: {ota_cmd}")
        self.command_engine.send(ota_cmd)
        self.command_engine.send_enter()

        # 等待进入升级模式
        matched, output = self.command_engine.expect(
            ["BL1: v", "usb ptr ep0_out.buf", "upgrade   .... 2"],
            timeout=60
        )

        if any(keyword in output for keyword in ["BL1: v", "usb ptr ep0_out.buf", "upgrade   .... 2"]):
            logger.info("成功进入USB OTA升级模式")
            return True

        logger.error("无法进入USB OTA升级模式")
        return False

    def enter_linux_mode(self) -> bool:
        """从启动和升级等待模式进入Linux操作系统"""
        logger.info("正在进入Linux操作系统...")

        linux_cmd = "00010100011"
        logger.info(f"发送命令: {linux_cmd}")
        self.command_engine.send(linux_cmd)
        self.command_engine.send_enter()

        # 等待登录提示（Linux启动需要较长时间，期间定期发送回车唤醒）
        import time
        start_time = time.time()
        timeout = 180

        while time.time() - start_time < timeout:
            # 检查是否已有输出
            current_text = self._get_accumulated_text()
            if "acme login:" in current_text:
                logger.info("成功进入Linux操作系统")
                return True

            # 发送回车尝试唤醒
            logger.debug("发送回车尝试唤醒Linux提示符...")
            self.command_engine.send_enter()

            # 等待一段时间再检查
            time.sleep(5)

        # 最后检查一次
        current_text = self._get_accumulated_text()
        if "acme login:" in current_text:
            logger.info("成功进入Linux操作系统")
            return True

        logger.error("无法进入Linux操作系统")
        return False

    def enter_rtt_mode(self) -> bool:
        """从启动和升级等待模式进入RTT操作系统"""
        logger.info("正在进入RTT操作系统...")

        rtt_cmd = "00010100010"
        logger.info(f"发送命令: {rtt_cmd}")
        self.command_engine.send(rtt_cmd)
        self.command_engine.send_enter()

        # 等待RTT提示符（期间定期发送回车唤醒）
        import time
        start_time = time.time()
        timeout = 120

        while time.time() - start_time < timeout:
            # 检查是否已有输出
            current_text = self._get_accumulated_text()
            if "msh" in current_text and ">" in current_text:
                logger.info("成功进入RTT操作系统")
                return True

            # 发送回车尝试唤醒
            logger.debug("发送回车尝试唤醒RTT提示符...")
            self.command_engine.send_enter()

            # 等待一段时间再检查
            time.sleep(5)

        # 最后检查一次
        current_text = self._get_accumulated_text()
        if "msh" in current_text and ">" in current_text:
            logger.info("成功进入RTT操作系统")
            return True

        logger.error("无法进入RTT操作系统")
        return False

    def login_linux(self, username: str = "root", password: str = "") -> bool:
        """登录Linux系统"""
        logger.info("正在登录Linux系统...")

        # 发送用户名
        self.command_engine.send(username)
        self.command_engine.send_enter()
        time.sleep(1)

        # 发送密码（如果有）
        if password:
            self.command_engine.send(password)
            self.command_engine.send_enter()
        else:
            self.command_engine.send_enter()

        # 等待登录成功
        matched, output = self.command_engine.expect(
            [r"root@acme.*[#$]", r"#\s*$", r"\$\s*$"],
            timeout=30
        )

        if matched:
            logger.info("成功登录Linux系统")
            return True

        logger.error("Linux登录失败")
        return False

    def login_rtt(self) -> bool:
        """登录RTT系统"""
        logger.info("正在登录RTT系统...")

        # RTT通常无需登录，直接提示
        matched, output = self.command_engine.expect(
            ["msh\\s*>", "finsh\\s*>>"],
            timeout=30
        )

        if matched:
            logger.info("成功进入RTT系统")
            return True

        logger.error("RTT登录失败")
        return False
