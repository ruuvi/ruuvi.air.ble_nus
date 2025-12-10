/*
 * Copyright (c) 2018 Nordic Semiconductor ASA
 *
 * SPDX-License-Identifier: LicenseRef-Nordic-5-Clause
 */

/** @file
 *  @brief Nordic UART Service Client sample
 */

#include <errno.h>
#include <zephyr/kernel.h>
#include <zephyr/device.h>
#include <zephyr/devicetree.h>
#include <zephyr/sys/byteorder.h>
#include <zephyr/sys/printk.h>

#include <zephyr/bluetooth/bluetooth.h>
#include <zephyr/bluetooth/hci.h>
#include <zephyr/bluetooth/conn.h>
#include <zephyr/bluetooth/uuid.h>
#include <zephyr/bluetooth/gatt.h>

#include <bluetooth/services/nus.h>
#include <bluetooth/services/nus_client.h>
#include <bluetooth/gatt_dm.h>
#include <bluetooth/scan.h>

#include <dk_buttons_and_leds.h>

#include <zephyr/settings/settings.h>

#if IS_ENABLED(CONFIG_USB_CDC_ACM)
#include <zephyr/usb/usb_device.h>
#include <uart_async_adapter.h>
#endif
#include <zephyr/drivers/uart.h>

#include <zephyr/logging/log.h>
#include <zephyr/sys/sys_heap.h>
#include "common.h"
#include "uart_req.h"
#include "uart_tx.h"
#include "tlog.h"

#define LOG_MODULE_NAME central_uart
LOG_MODULE_REGISTER(LOG_MODULE_NAME, LOG_LEVEL_INF);

#define RUUVI_SERVICE_UUID (0xFC98)

#define NUS_WRITE_TIMEOUT	K_MSEC(500)
#define UART_WAIT_FOR_BUF_DELAY K_MSEC(50)
#define UART_RX_TIMEOUT		50000 /* Wait for RX complete event time in microseconds. */

static const struct device *uart = DEVICE_DT_GET(DT_CHOSEN(nordic_nus_uart));
static struct k_work_delayable uart_work;

K_SEM_DEFINE(nus_write_sem, 0, 1);
static K_SEM_DEFINE(connected_sem, 0, 1);
static K_SEM_DEFINE(disconnected_sem, 0, 1);

static K_FIFO_DEFINE(fifo_uart_rx_data);

static struct bt_conn *default_conn;
static struct bt_nus_client nus_client;

bool write_buf_to_nus(const uint8_t *p_data, const uint16_t len)
{
	LOG_HEXDUMP_INF(p_data, len, "Write data to BT_NUS:");
	int err = bt_nus_client_send(&nus_client, p_data, len);
	if (err) {
		LOG_ERR("Failed to write to BT_NUS (err %d)", err);
		return false;
	}
	err = k_sem_take(&nus_write_sem, NUS_WRITE_TIMEOUT);
	if (err) {
		LOG_ERR("BT_NUS send timeout");
		return false;
	}
	return true;
}

static void ble_data_sent(struct bt_nus_client *nus, uint8_t err, const uint8_t *const data,
			  uint16_t len)
{
	ARG_UNUSED(nus);
	ARG_UNUSED(data);
	ARG_UNUSED(len);

	k_sem_give(&nus_write_sem);

	if (err) {
		LOG_WRN("ATT error code: 0x%02X", err);
	}
}

static void nus_cb_unsubscribed(struct bt_nus_client *nus)
{
	ARG_UNUSED(nus);

	LOG_INF("NUS unsubscribed");
}

static size_t calc_hex_encoded_buf_len(const uint16_t len, const size_t prefix_len,
				       const size_t suffix_len)
{
	const size_t encoded_str_len =
		prefix_len + ((len > 0) ? (len * 3 - 1) : 0) + suffix_len + 1;
	return encoded_str_len;
}

static void encode_buf_to_hex(char *const p_buf, const size_t buf_len, const uint8_t *p_data,
			      const uint16_t data_len, const char *const p_prefix,
			      const char *const p_suffix)
{
	static const char *const p_hex_digits = "0123456789ABCDEF";
	const size_t prefix_len = strlen(p_prefix);
	const size_t suffix_len = strlen(p_suffix);
	const size_t encoded_str_len = calc_hex_encoded_buf_len(data_len, prefix_len, suffix_len);
	if (buf_len < encoded_str_len) {
		LOG_ERR("%s: Buffer too small to encode data to hex, buf_len=%u, expected_len=%u",
			__func__, buf_len, encoded_str_len);
		if (buf_len > 0) {
			p_buf[0] = '\0';
		}
		return;
	}
	strcpy(p_buf, p_prefix);
	uint16_t offset = prefix_len;
	if (data_len > 0) {
		if (data_len > 1) {
			for (uint16_t i = 0; i < data_len - 1; i++) {
				p_buf[offset++] = p_hex_digits[p_data[i] >> 4];
				p_buf[offset++] = p_hex_digits[p_data[i] & 0x0F];
				p_buf[offset++] = ' ';
			}
		}
		p_buf[offset++] = p_hex_digits[p_data[data_len - 1] >> 4];
		p_buf[offset++] = p_hex_digits[p_data[data_len - 1] & 0x0F];
	}
	memcpy(&p_buf[offset], p_suffix, suffix_len);
}

static uint8_t ble_data_received(struct bt_nus_client *nus, const uint8_t *data, uint16_t len)
{
	ARG_UNUSED(nus);

	dk_set_led_off(LED_STATUS2);
	TLOG_INF("Received data from BT_NUS, len %u:", len);
	LOG_HEXDUMP_DBG(data, len, "Received data from BT_NUS:");

	uint8_t checksum = 0;
	for (uint16_t i = 0; i < len; ++i) {
		checksum += data[i];
	}

	const relaying_mode_e mode = get_relaying_mode();

	if (RELAYING_MODE_UART_BINARY == mode) {
		if (!uart_tx_writeln_buf_binary(data, len)) {
			TLOG_ERR("%s: uart_tx_writeln_buf_binary failed to send %u bytes", __func__,
				 len);
		} else {
			uart_tx_wait();
		}
	} else {
		const bool is_rtt_mode = (RELAYING_MODE_RTT == mode) ? true : false;
		const char *const p_prefix = is_rtt_mode ? "" : "$ ";
		const char *const p_suffix = is_rtt_mode ? "" : "\r\n";
		const size_t encoded_str_len =
			calc_hex_encoded_buf_len(len, strlen(p_prefix), strlen(p_suffix));
		struct uart_tx_data_t *p_tx = uart_tx_data_alloc(encoded_str_len, is_rtt_mode);
		if (NULL == p_tx) {
			TLOG_ERR("%s: Not able to allocate buffer for sending %u bytes: %.*s",
				 __func__, encoded_str_len, len, data);
		} else {
			encode_buf_to_hex(p_tx->data, encoded_str_len, data, len, p_prefix,
					  p_suffix);
			p_tx->len -= 1; // Do not need to send the last '\0' character
			uart_tx_write(p_tx);
			uart_tx_wait();
		}
	}
	dk_set_led_on(LED_STATUS2);

	return BT_GATT_ITER_CONTINUE;
}

static void uart_cb(const struct device *dev, struct uart_event *evt, void *user_data)
{
	ARG_UNUSED(dev);

	static bool disable_req;

	struct uart_rx_data_t *p_buf = NULL;

	switch (evt->type) {
	case UART_TX_DONE:
		uart_tx_on_tx_done(&evt->data.tx);
		break;

	case UART_RX_RDY: {
		p_buf = CONTAINER_OF(evt->data.rx.buf, struct uart_rx_data_t, data[0]);
		TLOG_DBG("UART_RX_RDY, recv_len %u, buf_len %u", evt->data.rx.len, p_buf->len);
		if (0 == evt->data.rx.len) {
			break;
		}
		if (disable_req) {
			break;
		}
		const uint16_t recv_len = (uint16_t)evt->data.rx.len;
		if (0 == recv_len) {
			break;
		}
		LOG_HEXDUMP_DBG(&p_buf->data[p_buf->len], recv_len, "UART_RX_RDY:");
		dk_set_led_off(LED_STATUS1);

		uart_rx_fifo_data_t *p_fifo_data = k_malloc(sizeof(*p_fifo_data) + recv_len);
		if (NULL == p_fifo_data) {
			LOG_WRN("Not able to allocate UART receive buffer");
			break;
		}
		memcpy(p_fifo_data->data, &evt->data.rx.buf[p_buf->len], recv_len);
		p_fifo_data->len = recv_len;
		k_fifo_put(&fifo_uart_rx_data, p_fifo_data);
		p_buf->len += recv_len;
		break;
	}

	case UART_RX_DISABLED:
		TLOG_DBG("UART_RX_DISABLED");
		disable_req = false;

		p_buf = k_malloc(sizeof(*p_buf));
		if (NULL != p_buf) {
			p_buf->len = 0;
		} else {
			TLOG_WRN("UART_RX_DISABLED: Not able to allocate UART receive buffer");
			k_work_reschedule(&uart_work, UART_WAIT_FOR_BUF_DELAY);
			return;
		}

		uart_rx_enable(uart, p_buf->data, sizeof(p_buf->data), UART_RX_TIMEOUT);

		break;

	case UART_RX_BUF_REQUEST:
		TLOG_DBG("UART_RX_BUF_REQUEST");
		p_buf = k_malloc(sizeof(*p_buf));
		if (NULL != p_buf) {
			p_buf->len = 0;
			uart_rx_buf_rsp(uart, p_buf->data, sizeof(p_buf->data));
		} else {
			LOG_WRN("UART_RX_BUF_REQUEST: Not able to allocate UART receive buffer");
		}

		break;

	case UART_RX_BUF_RELEASED:
		TLOG_DBG("UART_RX_BUF_RELEASED");
		p_buf = CONTAINER_OF(evt->data.rx_buf.buf, struct uart_rx_data_t, data[0]);

		if (NULL != p_buf) {
			k_free(p_buf);
		}

		break;

	case UART_TX_ABORTED:
		uart_tx_on_tx_aborted(uart, &evt->data.tx);
		LOG_DBG("UART_TX_ABORTED");
		break;

	default:
		break;
	}
}

static void uart_work_handler(struct k_work *item)
{
	struct uart_rx_data_t *p_buf = k_malloc(sizeof(*p_buf));
	if (NULL != p_buf) {
		p_buf->len = 0;
	} else {
		LOG_WRN("Not able to allocate UART receive buffer");
		k_work_reschedule(&uart_work, UART_WAIT_FOR_BUF_DELAY);
		return;
	}

	uart_rx_enable(uart, p_buf->data, sizeof(p_buf->data), UART_RX_TIMEOUT);
}

#ifdef CONFIG_UART_ASYNC_ADAPTER
UART_ASYNC_ADAPTER_INST_DEFINE(async_adapter);
#else
#define async_adapter NULL
#endif

#if IS_ENABLED(CONFIG_USB_CDC_ACM)
static bool uart_test_async_api(const struct device *dev)
{
	const struct uart_driver_api *api = (const struct uart_driver_api *)dev->api;

	return (api->callback_set != NULL);
}
#endif

static bool uart_init(void)
{
	if (!device_is_ready(uart)) {
		TLOG_ERR("UART device not ready");
		return false;
	}

#if IS_ENABLED(CONFIG_USB_CDC_ACM)
	if (IS_ENABLED(CONFIG_USB_DEVICE_STACK)) {
		int err = usb_enable(NULL);
		if ((0 != err) && (err != -EALREADY)) {
			LOG_ERR("Failed to enable USB, err %d", err);
			return false;
		}
	}
#endif

	struct uart_rx_data_t *rx = k_malloc(sizeof(*rx));
	if (NULL != rx) {
		rx->len = 0;
	} else {
		TLOG_ERR("Not able to allocate UART receive buffer");
		return false;
	}

	k_work_init_delayable(&uart_work, uart_work_handler);

#if IS_ENABLED(CONFIG_USB_CDC_ACM)
	if (IS_ENABLED(CONFIG_UART_ASYNC_ADAPTER) && !uart_test_async_api(uart)) {
		/* Implement API adapter */
		uart_async_adapter_init(async_adapter, uart);
		uart = async_adapter;
	}

	if (IS_ENABLED(CONFIG_UART_LINE_CTRL)) {
		LOG_INF("Wait for DTR");
		while (true) {
			dk_set_led_on(LED_STATUS1);
			k_msleep(50);
			uint32_t dtr = 0;
			uart_line_ctrl_get(uart, UART_LINE_CTRL_DTR, &dtr);
			if (dtr) {
				break;
			}
			dk_set_led_off(LED_STATUS1);
			k_msleep(50);
		}
		LOG_INF("DTR set");
		dk_set_led_on(LED_STATUS1);
		int err = uart_line_ctrl_set(uart, UART_LINE_CTRL_DCD, 1);
		if (0 != err) {
			LOG_WRN("Failed to set DCD, ret code %d", err);
		}
		err = uart_line_ctrl_set(uart, UART_LINE_CTRL_DSR, 1);
		if (0 != err) {
			LOG_WRN("Failed to set DSR, ret code %d", err);
		}
	}
#endif

	int err = uart_callback_set(uart, uart_cb, NULL);
	if (0 != err) {
		TLOG_ERR("Failed to set UART callback (err %d)", err);
		return false;
	}

	if (0 != uart_rx_enable(uart, rx->data, sizeof(rx->data), UART_RX_TIMEOUT)) {
		TLOG_ERR("Failed to enable UART RX");
		return false;
	}
	return true;
}

static void discovery_complete(struct bt_gatt_dm *dm, void *context)
{
	struct bt_nus_client *nus = context;
	TLOG_INF("Service discovery completed");

	bt_gatt_dm_data_print(dm);

	bt_nus_handles_assign(dm, nus);
	bt_nus_subscribe_receive(nus);

	bt_gatt_dm_data_release(dm);
}

static void discovery_service_not_found(struct bt_conn *conn, void *context)
{
	TLOG_INF("Service not found");
}

static void discovery_error(struct bt_conn *conn, int err, void *context)
{
	TLOG_WRN("Error while discovering GATT database: (%d)", err);
}

struct bt_gatt_dm_cb discovery_cb = {
	.completed = discovery_complete,
	.service_not_found = discovery_service_not_found,
	.error_found = discovery_error,
};

static void gatt_discover(struct bt_conn *conn)
{
	if (conn != default_conn) {
		return;
	}

	int err = bt_gatt_dm_start(conn, BT_UUID_NUS_SERVICE, &discovery_cb, &nus_client);
	if (0 != err) {
		TLOG_ERR("could not start the discovery procedure, error "
			 "code: %d",
			 err);
	}
}

static void exchange_func(struct bt_conn *conn, uint8_t err, struct bt_gatt_exchange_params *params)
{
	if (!err) {
		TLOG_INF("MTU exchange done");
	} else {
		TLOG_WRN("MTU exchange failed (err %" PRIu8 ")", err);
	}
}

static void connected(struct bt_conn *conn, uint8_t conn_err)
{
	char addr[BT_ADDR_LE_STR_LEN];

	bt_addr_le_to_str(bt_conn_get_dst(conn), addr, sizeof(addr));

	if (0 != conn_err) {
		TLOG_INF("Failed to connect to %s, 0x%02x %s", addr, conn_err,
			 bt_hci_err_to_str(conn_err));

		if (default_conn == conn) {
			bt_conn_unref(default_conn);
			default_conn = NULL;
		}
		k_sem_give(&connected_sem);

		return;
	}

	default_conn = bt_conn_ref(conn);
	TLOG_INF("Connected: %s", addr);
	uart_tx_println("# ", "CONNECTED");
	dk_set_led_on(LED_STATUS2);

	static struct bt_gatt_exchange_params exchange_params = {
		.func = &exchange_func,
	};

	int err = bt_gatt_exchange_mtu(conn, &exchange_params);
	if (0 != err) {
		TLOG_WRN("MTU exchange failed (err %d)", err);
	}

	err = bt_conn_set_security(conn, BT_SECURITY_L1);
	if (0 != err) {
		TLOG_WRN("Failed to set security: %d", err);
	}
	gatt_discover(conn);

	k_sem_give(&connected_sem);
}

static void disconnected(struct bt_conn *conn, uint8_t reason)
{
	char addr[BT_ADDR_LE_STR_LEN];

	bt_addr_le_to_str(bt_conn_get_dst(conn), addr, sizeof(addr));

	TLOG_INF("Disconnected: %s, reason 0x%02x %s", addr, reason, bt_hci_err_to_str(reason));
	uart_tx_println("# ", "DISCONNECTED");

	if (default_conn != conn) {
		return;
	}

	bt_conn_unref(default_conn);
	default_conn = NULL;
	dk_set_led_off(LED_STATUS2);

	k_sem_give(&disconnected_sem);
}

static void security_changed(struct bt_conn *conn, bt_security_t level, enum bt_security_err err)
{
	char addr[BT_ADDR_LE_STR_LEN];

	bt_addr_le_to_str(bt_conn_get_dst(conn), addr, sizeof(addr));

	if (0 == err) {
		TLOG_INF("Security changed: %s level %u", addr, level);
	} else {
		TLOG_WRN("Security failed: %s level %u err %d %s", addr, level, err,
			 bt_security_err_to_str(err));
	}

	gatt_discover(conn);
}

BT_CONN_CB_DEFINE(conn_callbacks) = {
	.connected = connected, .disconnected = disconnected, .security_changed = security_changed};

static void scan_filter_match(struct bt_scan_device_info *device_info,
			      struct bt_scan_filter_match *filter_match, bool connectable)
{
	char addr[BT_ADDR_LE_STR_LEN];

	bt_addr_le_to_str(device_info->recv_info->addr, addr, sizeof(addr));

	TLOG_INF("Filters matched. Address: %s connectable: %d", addr, connectable);

	uart_tx_println("# ", "SCAN: %s (connectable: %d)", addr, connectable);
}

static bool nus_client_init(void)
{
	int err;
	struct bt_nus_client_init_param init = {.cb = {
							.received = &ble_data_received,
							.sent = &ble_data_sent,
							.unsubscribed = &nus_cb_unsubscribed,
						}};

	err = bt_nus_client_init(&nus_client, &init);
	if (0 != err) {
		TLOG_ERR("BT_NUS Client initialization failed (err %d)", err);
		return false;
	}

	LOG_INF("BT_NUS Client module initialized");
	return true;
}

static bool scan_init(const bool flag_scan_ruuvi)
{
	struct bt_scan_init_param scan_init = {
		.connect_if_match = false,
	};

	bt_scan_init(&scan_init);

	if (flag_scan_ruuvi) {
		int err = bt_scan_filter_add(BT_SCAN_FILTER_TYPE_UUID,
					     BT_UUID_DECLARE_16(RUUVI_SERVICE_UUID));
		if (0 != err) {
			TLOG_ERR("bt_scan_filter_add failed (err %d)", err);
			return false;
		}
	} else {
		int err = bt_scan_filter_add(BT_SCAN_FILTER_TYPE_UUID, BT_UUID_NUS_SERVICE);
		if (0 != err) {
			TLOG_ERR("bt_scan_filter_add failed (err %d)", err);
			return false;
		}
	}

	int err = bt_scan_filter_enable(BT_SCAN_UUID_FILTER, false);
	if (0 != err) {
		TLOG_ERR("Filters cannot be turned on (err %d)", err);
		return false;
	}

	TLOG_INF("Scan module initialized");
	return true;
}

static void auth_cancel(struct bt_conn *conn)
{
	char addr[BT_ADDR_LE_STR_LEN];

	bt_addr_le_to_str(bt_conn_get_dst(conn), addr, sizeof(addr));

	TLOG_INF("Pairing cancelled: %s", addr);
}

static void pairing_complete(struct bt_conn *conn, bool bonded)
{
	char addr[BT_ADDR_LE_STR_LEN];

	bt_addr_le_to_str(bt_conn_get_dst(conn), addr, sizeof(addr));

	TLOG_INF("Pairing completed: %s, bonded: %d", addr, bonded);
}

static void pairing_failed(struct bt_conn *conn, enum bt_security_err reason)
{
	char addr[BT_ADDR_LE_STR_LEN];

	bt_addr_le_to_str(bt_conn_get_dst(conn), addr, sizeof(addr));

	TLOG_WRN("Pairing failed conn: %s, reason %d %s", addr, reason,
		 bt_security_err_to_str(reason));
}

static struct bt_conn_auth_cb conn_auth_callbacks = {
	.cancel = auth_cancel,
};

static struct bt_conn_auth_info_cb conn_auth_info_callbacks = {.pairing_complete = pairing_complete,
							       .pairing_failed = pairing_failed};

bool connect_ble_nus(const uint8_t *const p_mac)
{
	const bt_addr_le_t addr = {
		.type = BT_ADDR_LE_RANDOM,
		.a = {{
			p_mac[5],
			p_mac[4],
			p_mac[3],
			p_mac[2],
			p_mac[1],
			p_mac[0],
		}},
	};

	struct bt_conn *conn = NULL;
	int err = bt_conn_le_create(&addr, BT_CONN_LE_CREATE_CONN, BT_LE_CONN_PARAM_DEFAULT, &conn);
	if (0 != err) {
		TLOG_ERR("bt_conn_le_create failed, err %d", err);
		return false;
	}
	char addr_str[BT_ADDR_LE_STR_LEN];
	bt_addr_le_to_str(bt_conn_get_dst(conn), addr_str, sizeof(addr_str));
	TLOG_INF("Connecting to %s...", addr_str);
	if (0 != k_sem_take(&connected_sem, K_SECONDS(4))) {
		TLOG_WRN("%s: Could not connect to the device - timeout", __func__);
	}
	bt_conn_unref(conn);
	if (NULL == default_conn) {
		TLOG_ERR("%s: Failed to connect to the device", __func__);
		return false;
	}
	return true;
}

bool disconnect_ble_nus(void)
{
	if (NULL == default_conn) {
		TLOG_WRN("No connection to disconnect");
		return false;
	}
	TLOG_INF("Disconnecting from BT_NUS");
	int err = bt_conn_disconnect(default_conn, BT_HCI_ERR_REMOTE_USER_TERM_CONN);
	if (0 != err) {
		TLOG_ERR("Failed to disconnect from BT_NUS (err %d)", err);
		return false;
	}
	if (0 != k_sem_take(&disconnected_sem, K_SECONDS(4))) {
		TLOG_WRN("%s: Could not disconnect to the device - timeout", __func__);
		return false;
	}
	return true;
}

bool scan_ble_nus_start(const bool flag_scan_ruuvi)
{
	if (flag_scan_ruuvi) {
		TLOG_INF("Start scanning for Ruuvi services...");
	} else {
		TLOG_INF("Start scanning for NUS...");
	}
	if (!scan_init(flag_scan_ruuvi)) {
		TLOG_ERR("scan_init failed");
		return false;
	}
	int err = bt_scan_start(BT_SCAN_TYPE_SCAN_ACTIVE);
	if (0 != err) {
		TLOG_ERR("Scanning failed to start (err %d)", err);
		return false;
	}
	TLOG_INF("Scanning successfully started");
	return true;
}

bool scan_ble_nus_stop(void)
{
	TLOG_INF("Stop scanning...");
	int err = bt_scan_stop();
	if ((0 != err) && (err != -EALREADY)) {
		TLOG_ERR("Stop LE scan failed (err %d)", err);
	}
	TLOG_INF("Scanning successfully stopped");
	return true;
}

BT_SCAN_CB_INIT(scan_cb, &scan_filter_match, NULL, NULL, NULL);

void err_handler(void)
{
	while (1) {
		dk_set_led_on(LED_STATUS2);
		k_msleep(100);
		dk_set_led_off(LED_STATUS2);
		k_msleep(100);
	}
}

int main(void)
{
	LOG_INF("system_heap:");
	extern struct sys_heap _system_heap;
	sys_heap_print_info(&_system_heap, false);

	int err = dk_leds_init();
	if (0 != err) {
		LOG_ERR("Cannot init LEDs (err: %d)", err);
	}

#if 1
	err = bt_conn_auth_cb_register(&conn_auth_callbacks);
	if (0 != err) {
		TLOG_ERR("Failed to register authorization callbacks.");
		err_handler();
		return 0;
	}
	err = bt_conn_auth_info_cb_register(&conn_auth_info_callbacks);
	if (0 != err) {
		TLOG_ERR("Failed to register authorization info callbacks.");
		err_handler();
		return 0;
	}

	bt_scan_cb_register(&scan_cb);

	err = bt_enable(NULL);
	if (0 != err) {
		TLOG_ERR("Bluetooth init failed (err %d)", err);
		err_handler();
		return 0;
	}
	TLOG_INF("Bluetooth initialized");

	if (IS_ENABLED(CONFIG_SETTINGS)) {
		settings_load();
	}

	if (!uart_init()) {
		TLOG_ERR("uart_init failed");
		err_handler();
		return 0;
	}
	if (!uart_tx_thread_start(uart)) {
		TLOG_ERR("uart_tx_thread_start failed");
		err_handler();
		return 0;
	}

	if (!nus_client_init()) {
		TLOG_ERR("nus_client_init failed");
		err_handler();
		return 0;
	}
#endif

	print_welcome_msg_on_bootup();

	TLOG_INF("Ready to handle commands from UART");
	for (;;) {
		/* Wait indefinitely for data to be sent over Bluetooth */
		struct uart_rx_fifo_data_t *p_buf = k_fifo_get(&fifo_uart_rx_data, K_FOREVER);

		LOG_HEXDUMP_INF(p_buf->data, p_buf->len, "Received data from UART");

		for (uint32_t i = 0; i < p_buf->len; i++) {
			uart_req_handle_char(p_buf->data[i]);
		}
		k_free(p_buf);
		dk_set_led_on(LED_STATUS1);
	}
}
