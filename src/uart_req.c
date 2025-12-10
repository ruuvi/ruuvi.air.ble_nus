/**
 * @copyright Ruuvi Innovations Ltd, license BSD-3-Clause.
 */

#include "uart_req.h"
#include <stdio.h>
#include <stdlib.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/reboot.h>
#include "common.h"
#include "uart_tx.h"
#include "tlog.h"

#define LOG_MODULE_NAME uart_req
LOG_MODULE_REGISTER(LOG_MODULE_NAME, LOG_LEVEL_INF);

#define UART_REQ_BUF_SIZE (256U)
#define MAX_TX_BUF_SIZE	  (CONFIG_BT_L2CAP_TX_MTU - 3)

static char g_uart_req_buf[UART_REQ_BUF_SIZE];
static uint16_t g_uart_req_buf_idx = 0;
static uint8_t g_tx_buf[MAX_TX_BUF_SIZE];
static bool g_flag_connected = false;
static relaying_mode_e g_relaying_mode = RELAYING_MODE_UART_HEX;

relaying_mode_e get_relaying_mode(void)
{
	return g_relaying_mode;
}

static void writeln_uart_comment(const char *const p_str)
{
	uart_tx_println("# ", "%s", p_str);
}

static void println_uart_respond_ok(void)
{
	TLOG_INF("Print respond: OK");
	uart_tx_println("! ", "OK");
}

static void println_uart_respond_error(const char *const p_fmt, ...)
{
	TLOG_WRN("Print respond: ERROR");
	va_list args;
	va_start(args, p_fmt);
	uart_tx_vprintln("! ERROR: ", p_fmt, args);
	va_end(args);
}

static void handle_uart_request_help(void)
{
	writeln_uart_comment("Available commands:");
	writeln_uart_comment("  ?                   - print this help");
	writeln_uart_comment(
		"  c XX:XX:XX:XX:XX:XX - connect to BT_NUS with the specified MAC address");
	writeln_uart_comment("  d                   - disconnect");
	writeln_uart_comment("  s                   - scan for NUS services for 5 seconds");
	writeln_uart_comment("  S                   - scan for Ruuvi services for 5 seconds");
	writeln_uart_comment(
		"  w XX XX ...         - write bytes to the BT_NUS (XX are hexadecimal values)");
	writeln_uart_comment("  r                   - reboot");
	writeln_uart_comment("  b                   - switch to binary mode");
	writeln_uart_comment(
		"  t                   - don't relay data to UART, only print logs to RTT");
	writeln_uart_comment(
		"In binary mode, the data received from BT_NUS will be relayed to UART as is,");
	writeln_uart_comment("but each received packed will be framed as follows:");
	writeln_uart_comment("24 LL DD DD ... DD CS 0D 0A");
	writeln_uart_comment(
		"where LL is the length of the data, DD are data bytes, and CS is the checksum");
	writeln_uart_comment(
		"0x24 ('$') is the start of the frame, 0x0D 0x0A is the end of the frame");
	writeln_uart_comment("");
	k_sleep(K_MSEC(100));
	println_uart_respond_ok();
}

static bool parse_hex_byte(const char **p_p_str, const char expected_delimiter,
			   uint8_t *const p_byte)
{
	const char *p_str = *p_p_str;
	char *p_end = NULL;
	const unsigned long res = strtoul(p_str, &p_end, 16);
	if ((res > 0xFFU) || ((void *)p_end != (void *)(p_str + 2))) {
		return false;
	}
	if (expected_delimiter == *p_end) {
		p_str += 3;
	} else if ('\0' == *p_end) {
		p_str += 2;
	} else {
		return false;
	}
	*p_byte = (uint8_t)res;
	*p_p_str = p_str;

	return true;
}

/**
 * @brief Function for handling a 'connect' request over the UART.
 * @param[in] p_cmd Pointer to the string containing the command to be processed.
 *            The command is expected to be in the format:
 *           "c XX:XX:XX:XX:XX:XX" where XX are hexadecimal values (MAC address).
 */
static void handle_uart_request_connect(const char *const p_cmd)
{
	const size_t cmd_len = strlen(p_cmd);
	if (0 == cmd_len) {
		TLOG_ERR("Invalid command format");
		println_uart_respond_error("Invalid command format");
		return;
	}
	if (' ' != p_cmd[1]) {
		TLOG_ERR("Invalid separator after a command");
		println_uart_respond_error("Invalid separator after a command");
		return;
	}
	const char *p_data = (const uint8_t *)&p_cmd[2];
	if ('\0' == *p_data) {
		TLOG_ERR("No MAC address to connect");
		println_uart_respond_error("No MAC address to connect");
		return;
	}

	uint8_t mac_addr[6];
	for (size_t i = 0; i < 6; i++) {
		if (!parse_hex_byte(&p_data, ':', &mac_addr[i])) {
			TLOG_ERR("Invalid MAC address format");
			println_uart_respond_error("Invalid MAC address format");
			return;
		}
	}
	if ('\0' != *p_data) {
		TLOG_ERR("Invalid MAC address format");
		println_uart_respond_error("Invalid MAC address format");
		return;
	}
	uart_tx_println("# ", "Connect to BT_NUS with MAC address: %02X:%02X:%02X:%02X:%02X:%02X",
			mac_addr[0], mac_addr[1], mac_addr[2], mac_addr[3], mac_addr[4],
			mac_addr[5]);
	if (!connect_ble_nus(mac_addr)) {
		TLOG_ERR("Failed to connect to BT_NUS with MAC address: "
			 "%02X:%02X:%02X:%02X:%02X:%02X",
			 mac_addr[0], mac_addr[1], mac_addr[2], mac_addr[3], mac_addr[4],
			 mac_addr[5]);
		println_uart_respond_error("Failed to connect to BT_NUS with MAC address: "
					   "%02X:%02X:%02X:%02X:%02X:%02X",
					   mac_addr[0], mac_addr[1], mac_addr[2], mac_addr[3],
					   mac_addr[4], mac_addr[5]);
		return;
	}

	g_flag_connected = true;

	println_uart_respond_ok();
}

/**
 * @brief Function for handling a 'disconnect' request over the UART.
 * @param[in] p_cmd Pointer to the string containing the command to be processed.
 *            The command is expected to be in the format:
 *           "d"
 */
static void handle_uart_request_disconnect(const char *const p_cmd)
{
	const size_t cmd_len = strlen(p_cmd);
	if (0 == cmd_len) {
		TLOG_ERR("Invalid command format");
		println_uart_respond_error("Invalid command format");
		return;
	}
	if ('\0' != p_cmd[1]) {
		TLOG_ERR("Invalid separator after a command");
		println_uart_respond_error("Invalid separator after a command");
		return;
	}
	g_flag_connected = false;
	if (!disconnect_ble_nus()) {
		TLOG_ERR("Failed to disconnect from BT_NUS");
		println_uart_respond_error("Failed to disconnect from BT_NUS");
		return;
	}
	println_uart_respond_ok();
}

/**
 * @brief Function for handling a 'scan' request over the UART.
 * @param[in] p_cmd Pointer to the string containing the command to be processed.
 *            The command is expected to be in the format:
 *           "s" or "S"
 */
static void handle_uart_request_scan(const char *const p_cmd, const bool flag_scan_ruuvi)
{
	const size_t cmd_len = strlen(p_cmd);
	if (0 == cmd_len) {
		TLOG_ERR("Invalid command format");
		println_uart_respond_error("Invalid command format");
		return;
	}
	if ('\0' != p_cmd[1]) {
		TLOG_ERR("Invalid separator after a command");
		println_uart_respond_error("Invalid separator after a command");
		return;
	}
	if (!scan_ble_nus_start(flag_scan_ruuvi)) {
		TLOG_ERR("Failed to scan for BT_NUS");
		println_uart_respond_error("Failed to scan for BT_NUS");
		return;
	}
	k_msleep(5000);
	scan_ble_nus_stop();
	println_uart_respond_ok();
}

/**
 * @brief Function for handling a 'write' request over the UART.
 * @param[in] p_cmd Pointer to the string containing the command to be processed.
 * 		   The command is expected to be in the format:
 * 		   "w XX XX ..." where XX are hexadecimal values.
 */
static void handle_uart_request_write(const char *const p_cmd)
{
	const size_t cmd_len = strlen(p_cmd);
	if (0 == cmd_len) {
		TLOG_ERR("Invalid command format");
		println_uart_respond_error("Invalid command format");
		return;
	}
	if (' ' != p_cmd[1]) {
		TLOG_ERR("Invalid separator after a command");
		println_uart_respond_error("Invalid separator after a command");
		return;
	}
	const char *p_data = (const uint8_t *)&p_cmd[2];
	if ('\0' == *p_data) {
		TLOG_ERR("No data to write");
		println_uart_respond_error("No data to write");
		return;
	}
	uint16_t len = 0;
	while ('\0' != *p_data) {
		if (len >= MAX_TX_BUF_SIZE) {
			TLOG_ERR("Data too long to send over BLE, discard it");
			println_uart_respond_error("Data too long to send over BLE, discard it");
			return;
		}
		uint8_t byte_val = 0;
		if (!parse_hex_byte(&p_data, ' ', &byte_val)) {
			TLOG_ERR("Invalid data format");
			println_uart_respond_error("Invalid data format");
			return;
		}
		g_tx_buf[len] = byte_val;
		len += 1;
	}
	LOG_HEXDUMP_DBG(g_tx_buf, len, "Write data to BT_NUS:");
	if (!g_flag_connected) {
		TLOG_ERR("Not connected to BT_NUS, discard the data");
		println_uart_respond_error("Not connected to BT_NUS, discard the data");
		return;
	}
	if (!write_buf_to_nus(g_tx_buf, len)) {
		TLOG_ERR("Failed to send data over BLE connection");
		println_uart_respond_error("Failed to send data over BLE connection");
		return;
	}
	println_uart_respond_ok();
}

/**
 * @brief Function for handling a 'reboot' request over the UART.
 * @param[in] p_cmd Pointer to the string containing the command to be processed.
 * 		   The command is expected to be in the format:
 * 		   "r"
 */
static void handle_uart_request_reboot(const char *const p_cmd)
{
	const size_t cmd_len = strlen(p_cmd);
	if (0 == cmd_len) {
		TLOG_ERR("Invalid command format");
		println_uart_respond_error("Invalid command format");
		return;
	}
	if ('\0' != p_cmd[1]) {
		TLOG_ERR("Invalid separator after a command");
		println_uart_respond_error("Invalid separator after a command");
		return;
	}
	TLOG_INF("Reboot the device");
	k_sleep(K_MSEC(100));
	sys_reboot(SYS_REBOOT_COLD);
}

/**
 * @brief Function for handling a 'binary' request over the UART.
 * @param[in] p_cmd Pointer to the string containing the command to be processed.
 * 		   The command is expected to be in the format:
 * 		   "b"
 */
static void handle_uart_request_binary(const char *const p_cmd)
{
	const size_t cmd_len = strlen(p_cmd);
	if (0 == cmd_len) {
		TLOG_ERR("Invalid command format");
		println_uart_respond_error("Invalid command format");
		return;
	}
	if ('\0' != p_cmd[1]) {
		TLOG_ERR("Invalid separator after a command");
		println_uart_respond_error("Invalid separator after a command");
		return;
	}
	TLOG_INF("Set binary mode");
	g_relaying_mode = RELAYING_MODE_UART_BINARY;
	println_uart_respond_ok();
}

/**
 * @brief Function for handling a 'switch to RTT' request over the UART.
 * @param[in] p_cmd Pointer to the string containing the command to be processed.
 * 		   The command is expected to be in the format:
 * 		   "t"
 */
static void handle_uart_request_switch_to_rtt(const char *const p_cmd)
{
	const size_t cmd_len = strlen(p_cmd);
	if (0 == cmd_len) {
		TLOG_ERR("Invalid command format");
		println_uart_respond_error("Invalid command format");
		return;
	}
	if ('\0' != p_cmd[1]) {
		TLOG_ERR("Invalid separator after a command");
		println_uart_respond_error("Invalid separator after a command");
		return;
	}
	TLOG_INF("Set RTT mode");
	g_relaying_mode = RELAYING_MODE_RTT;
	println_uart_respond_ok();
}

static void decode_and_handle_uart_request(const char *const p_cmd)
{
	TLOG_INF("Received UART command: %s", p_cmd);
	switch (p_cmd[0]) {
	case '?':
		handle_uart_request_help();
		break;
	case 'c':
		handle_uart_request_connect(p_cmd);
		break;
	case 'd':
		handle_uart_request_disconnect(p_cmd);
		break;
	case 's':
		handle_uart_request_scan(p_cmd, false);
		break;
	case 'S':
		handle_uart_request_scan(p_cmd, true);
		break;
	case 'w':
		handle_uart_request_write(p_cmd);
		break;
	case 'r':
		handle_uart_request_reboot(p_cmd);
		break;
	case 'b':
		handle_uart_request_binary(p_cmd);
		break;
	case 't':
		handle_uart_request_switch_to_rtt(p_cmd);
		break;
	case '\0':
		break;
	default:
		println_uart_respond_error("Unknown command: %s", p_cmd);
		break;
	}
}

void uart_req_handle_char(const char ch)
{
	if (g_uart_req_buf_idx >= UART_REQ_BUF_SIZE) {
		TLOG_WRN("UART request buffer overflow, discard the data");
		g_uart_req_buf_idx = 0;
	}
	if ((ch == '\n') || (ch == '\r')) {
		g_uart_req_buf[g_uart_req_buf_idx] = '\0';
		if (g_uart_req_buf_idx > 0) {
			decode_and_handle_uart_request(g_uart_req_buf);
		}
		g_uart_req_buf_idx = 0;
	} else {
		g_uart_req_buf[g_uart_req_buf_idx++] = ch;
	}
}

void print_welcome_msg_on_bootup(void)
{
	writeln_uart_comment("");
	writeln_uart_comment("==== REBOOT ====");
	writeln_uart_comment("");
	handle_uart_request_help();
}
