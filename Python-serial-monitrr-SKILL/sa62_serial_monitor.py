import serial
import threading
import time
import sys
from typing import Optional
from collections import deque

class SA62SerialMonitor:
    def __init__(self, port: str = '88', baudrate: int = 115200,
                 bytesize: int = 8, parity: str = 'N', stopbits: int = 1):
        """
        初始化SA62/SA69系列SOC芯片的串口监控器

        Args:
            port: 串口号，默认为 '87'
            baudrate: 波特率，默认为 115200
            bytesize: 数据位，默认为 8
            parity: 校验位，默认为 'N'(无校验)
            stopbits: 停止位，默认为 1
        """
        self.port = f'COM{port}' if isinstance(port, int) or port.isdigit() else port
        self.baudrate = baudrate
        self.bytesize = bytesize
        self.parity = parity
        self.stopbits = stopbits
        self.serial_conn: Optional[serial.Serial] = None
        self.is_monitoring = False
        self.receive_thread: Optional[threading.Thread] = None

        # 高频ISP日志检测相关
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

    def connect(self) -> bool:
        """连接到串口"""
        try:
            self.serial_conn = serial.Serial(
                port=self.port,
                baudrate=self.baudrate,
                bytesize=self.bytesize,
                parity=self.parity,
                stopbits=self.stopbits,
                timeout=1
            )
            print(f"成功连接到 {self.port}，波特率: {self.baudrate}")
            return True
        except Exception as e:
            print(f"连接串口失败: {e}")
            return False

    def disconnect(self):
        """断开串口连接"""
        self.is_monitoring = False
        if self.receive_thread and self.receive_thread.is_alive():
            self.receive_thread.join(timeout=2)

        if self.serial_conn and self.serial_conn.is_open:
            self.serial_conn.close()
            print(f"已断开串口 {self.port}")

    def send_command(self, command: str):
        """发送命令到串口"""
        if self.serial_conn and self.serial_conn.is_open:
            # 确保命令以换行符结尾，模拟回车
            command_bytes = command.strip() + '\n'
            self.serial_conn.write(command_bytes.encode('utf-8'))
            print(f"已发送命令: {command}")
        else:
            print("串口未连接")

    def read_data(self):
        """读取串口数据的线程函数"""
        while self.is_monitoring and self.serial_conn and self.serial_conn.is_open:
            try:
                if self.serial_conn.in_waiting > 0:
                    data = self.serial_conn.read(self.serial_conn.in_waiting).decode('utf-8', errors='ignore')
                    if data:
                        print(data, end='')
                        self._check_isp_high_frequency_logs(data)
                time.sleep(0.01)  # 小延迟避免过度占用CPU
            except Exception as e:
                print(f"读取数据时出错: {e}")
                break

    def _check_isp_high_frequency_logs(self, data):
        """检查是否有高频ISP日志输出"""
        current_time = time.time()

        # 检查是否在冷却时间内
        if current_time - self.last_reboot_time < self.reboot_cooldown:
            return

        # 检查数据中是否包含ISP错误日志
        for pattern in self.isp_error_patterns:
            if pattern in data:
                self.isp_log_timestamps.append(current_time)
                break

        # 检查是否达到高频条件
        if len(self.isp_log_timestamps) >= self.min_log_count_for_reboot:
            # 检查这些日志是否在指定时间窗口内
            oldest_time = self.isp_log_timestamps[0]
            time_window = current_time - oldest_time

            if time_window < self.high_frequency_threshold:
                print(f"\n[自动重启] 检测到高频ISP日志输出（{len(self.isp_log_timestamps)}条在{time_window:.1f}秒内），正在发送重启命令...")
                self._send_reboot_sequence()
                self.last_reboot_time = current_time
                self.isp_log_timestamps.clear()  # 清空日志记录

    def _send_reboot_sequence(self):
        """发送重启序列：两次回车 + reboot命令"""
        if self.serial_conn and self.serial_conn.is_open:
            # 发送第一次回车
            self.serial_conn.write(b'\r\n')
            print("\n[发送] 第一次回车")
            time.sleep(0.5)

            # 发送第二次回车
            self.serial_conn.write(b'\r\n')
            print("[发送] 第二次回车")
            time.sleep(0.5)

            # 发送reboot命令
            reboot_cmd = 'reboot\n'
            self.serial_conn.write(reboot_cmd.encode('utf-8'))
            print(f"[发送] 命令: {reboot_cmd.strip()}")

    def start_monitoring(self):
        """开始监控串口"""
        if not self.serial_conn or not self.serial_conn.is_open:
            print("请先连接串口")
            return

        self.is_monitoring = True
        self.receive_thread = threading.Thread(target=self.read_data, daemon=True)
        self.receive_thread.start()
        print("开始监控串口数据...")

    def stop_monitoring(self):
        """停止监控串口"""
        self.is_monitoring = False
        if self.receive_thread and self.receive_thread.is_alive():
            self.receive_thread.join(timeout=1)
        print("已停止监控串口")

    def interactive_menu(self):
        """交互式菜单，用于选择启动模式"""
        menu_options = {
            '1': ('00010100010', '进入RT-Thread的capture模式'),
            '2': ('00010100011', '进入Linux的record模式'),
            '3': ('00100000010', '进入USB的OTA升级模式'),
            '4': ('00110000010', '进入SPI的OTA升级模式'),
            'q': ('quit', '退出监控器')
        }

        print("\n=== SA62/SA69 开发板启动模式选择 ===")
        print("开发板上电后将显示启动菜单:")
        print("strap val:0x200008")
        print()
        print("****************************************************")
        print("input 00010100010--------capture")
        print("input 00010100011--------record")
        print("input 00100000010--------usb upgrade")
        print("input 00110000010--------spi upgrade")
        print("****************************************************")
        print("please input strap pin binary(h-l):")
        print()
        print("请选择启动模式:")
        for key, (cmd, desc) in menu_options.items():
            if key != 'q':
                print(f"{key}. {desc} (发送: {cmd})")
        print("q. 退出")
        print()

    def run_interactive_session(self):
        """运行交互式串口会话"""
        if not self.connect():
            return

        try:
            self.start_monitoring()

            # 显示启动信息
            print("\n等待开发板启动信息... (按 Ctrl+C 停止)")
            print("在出现 'please input strap pin binary(h-l):' 提示后，可以选择以下选项:")

            try:
                while True:
                    self.interactive_menu()

                    choice = input("\n请输入选择 (1-4 或 q): ").strip().lower()

                    if choice == 'q':
                        break
                    elif choice in ['1', '2', '3', '4']:
                        cmd, desc = [
                            ('00010100010', '进入RT-Thread的capture模式'),
                            ('00010100011', '进入Linux的record模式'),
                            ('00100000010', '进入USB的OTA升级模式'),
                            ('00110000010', '进入SPI的OTA升级模式')
                        ][int(choice)-1]

                        print(f"\n即将发送命令: {cmd} ({desc})")
                        confirm = input("确认发送? (y/n): ").strip().lower()
                        if confirm == 'y':
                            self.send_command(cmd)
                            print("命令已发送，请等待设备响应...\n")
                        else:
                            print("已取消发送\n")
                    else:
                        print("无效选择，请重新输入\n")

            except (KeyboardInterrupt, EOFError):
                print("\n用户中断或输入结束")

        finally:
            self.disconnect()

def main():
    """主函数"""
    print("SA62/SA69系列SOC芯片串口监控器")
    print("="*40)

    # 创建监控器实例
    monitor = SA62SerialMonitor(port='88', baudrate=115200)

    # 运行交互式会话
    monitor.run_interactive_session()

if __name__ == "__main__":
    main()