/**
 * @copyright Ruuvi Innovations Ltd, license BSD-3-Clause.
 */

#include "uart_tx.h"
#include <zephyr/kernel.h>
#include <zephyr/kernel/thread.h>
#include "common.h"
#include "tlog.h"
#include "uart_req.h"

LOG_MODULE_REGISTER(uart_tx, LOG_LEVEL_INF);

#define UART_TX_STACK_SIZE (3 * 1024)
#define UART_TX_PRIORITY   5

static struct k_thread g_uart_tx_thread_data;
static K_THREAD_STACK_DEFINE(g_uart_tx_stack_area, UART_TX_STACK_SIZE);
static K_FIFO_DEFINE(g_uart_tx_fifo_data);
static K_SEM_DEFINE(g_uart_tx_done_sem, 0, 1);
static K_SEM_DEFINE(g_uart_tx_fifo_empty_sem, 0, 1);
static uint8_t *g_uart_tx_aborted_buf;
static size_t g_uart_tx_aborted_len;

static void uart_tx_entry_point(void *p1, void *p2, void *p3)
{
	const struct device *p_uart = p1;
	TLOG_INF("UART TX thread started, uart=%p", p_uart);
	while (1) {
		struct uart_tx_data_t *p_tx_data = k_fifo_get(&g_uart_tx_fifo_data, K_NO_WAIT);
		if (NULL == p_tx_data) {
			k_sem_give(&g_uart_tx_fifo_empty_sem);
			p_tx_data = k_fifo_get(&g_uart_tx_fifo_data, K_FOREVER);
			if (NULL == p_tx_data) {
				TLOG_ERR("Not able to get data from UART TX FIFO");
				continue;
			}
		}
		const uint16_t len = p_tx_data->len & UART_TX_DATA_LEN_MASK;
		TLOG_DBG("UART Tx: ready %u bytes (p_tx_data=%p)", len, p_tx_data);
		if (0 == len) {
			TLOG_ERR("Zero length data to send over UART");
			TLOG_DBG("%s: Free UART TX data buffer, ptr %p", __func__, p_tx_data);
			k_free(p_tx_data);
			continue;
		}

		if (0 != (p_tx_data->len & UART_TX_DATA_LEN_FLAG_RTT_MODE)) {
			LOG_INF("Received data from BT_NUS: %.*s", len, p_tx_data->data);
		} else {
			uint16_t ofs = 0;
			while (ofs < len) {
				const uint16_t rem_len = len - ofs;
				const uint16_t tx_len = (rem_len <= MAX_UART_BUF_SIZE)
								? rem_len
								: MAX_UART_BUF_SIZE;

				LOG_HEXDUMP_DBG(&p_tx_data->data[ofs], tx_len, "UART Tx:");
				const int err = uart_tx(p_uart, &p_tx_data->data[ofs], tx_len,
							SYS_FOREVER_MS);
				if (0 != err) {
					TLOG_ERR("Failed to send data over UART (err %d)", err);
					TLOG_DBG("%s: Free UART TX data buffer, ptr %p", __func__,
						 p_tx_data);
					k_free(p_tx_data);
					continue;
				}
				k_sem_take(&g_uart_tx_done_sem, K_FOREVER);
				ofs += tx_len;
			}
		}
		TLOG_DBG("%s: Free UART TX data buffer, ptr %p", __func__, p_tx_data);
		k_free(p_tx_data);
	}
}

bool uart_tx_thread_start(const struct device *const p_uart)
{
	k_tid_t my_tid =
		k_thread_create(&g_uart_tx_thread_data, g_uart_tx_stack_area,
				K_THREAD_STACK_SIZEOF(g_uart_tx_stack_area), &uart_tx_entry_point,
				(void *)p_uart, NULL, NULL, UART_TX_PRIORITY, 0, K_NO_WAIT);
	if (0 == my_tid) {
		TLOG_ERR("Failed to create UART TX thread");
		return false;
	}
	TLOG_INF("UART TX thread created");
	return true;
}

void uart_tx_on_tx_done(const struct uart_event_tx *const p_evt_tx)
{
	TLOG_DBG("UART_TX_DONE");
	if ((0 == p_evt_tx->len) || (NULL == p_evt_tx->buf)) {
		k_sem_give(&g_uart_tx_done_sem);
		return;
	}

	k_sem_give(&g_uart_tx_done_sem);
}

void uart_tx_on_tx_aborted(const struct device *const p_uart,
			   const struct uart_event_tx *const p_evt_tx)
{
	if (NULL == g_uart_tx_aborted_buf) {
		g_uart_tx_aborted_buf = (uint8_t *)p_evt_tx->buf;
	}

	g_uart_tx_aborted_len += p_evt_tx->len;
	struct uart_tx_data_t *p_buf =
		CONTAINER_OF(g_uart_tx_aborted_buf, struct uart_tx_data_t, data[0]);

	int err = uart_tx(p_uart, &p_buf->data[g_uart_tx_aborted_len],
			  p_buf->len - g_uart_tx_aborted_len, SYS_FOREVER_MS);
	if (0 != err) {
		TLOG_ERR("%s: Failed to send data over UART (err %d)", __func__, err);
		k_sem_give(&g_uart_tx_done_sem);
	}
}

uart_tx_data_t *uart_tx_data_alloc(const uint16_t len, const bool flag_rtt_mode)
{
	const size_t tx_data_len = sizeof(uart_tx_data_t) + len;
	uart_tx_data_t *const p_data = k_malloc(tx_data_len);
	TLOG_DBG("Allocate UART TX data buffer, len %u, ptr %p", len, p_data);
	if (NULL == p_data) {
		TLOG_ERR("Not able to allocate %u bytes for UART TX data buffer", tx_data_len);
		return NULL;
	}
	p_data->len = len;
	if (flag_rtt_mode) {
		p_data->len |= UART_TX_DATA_LEN_FLAG_RTT_MODE;
	}
	return p_data;
}

void uart_tx_write(struct uart_tx_data_t *const p_tx)
{
	TLOG_DBG("%s: Put UART TX data buffer to FIFO, len %u, ptr %p", __func__, p_tx->len, p_tx);
	k_fifo_put(&g_uart_tx_fifo_data, p_tx);
}

void uart_tx_wait(void)
{
	k_sem_take(&g_uart_tx_fifo_empty_sem, K_FOREVER);
}

void uart_tx_write_str(const char *const p_str)
{
	const uint16_t len = (uint16_t)strlen(p_str);

	TLOG_DBG("Write string to UART (len %u): %s", len, p_str);

	struct uart_tx_data_t *p_tx = uart_tx_data_alloc(len, false);
	if (NULL == p_tx) {
		TLOG_ERR("%s: Not able to allocate buffer for sending %u bytes: %.*s", __func__,
			 len, len, p_str);
		return;
	}
	memcpy(p_tx->data, p_str, len);
	uart_tx_write(p_tx);
}

void uart_tx_writeln_str(const char *const p_str)
{
	const char *const p_suffix = "\r\n";
	const size_t len = strlen(p_str);
	const size_t suffix_len = strlen(p_suffix);
	const size_t buf_len = len + suffix_len;
	struct uart_tx_data_t *p_tx = uart_tx_data_alloc(buf_len, false);
	if (NULL == p_tx) {
		TLOG_ERR("%s: Not able to allocate buffer for sending %u bytes: %s", __func__,
			 buf_len, p_str);
		return;
	}
	strcpy(p_tx->data, p_str);
	memcpy(&p_tx->data[len], p_suffix, suffix_len);
	uart_tx_write(p_tx);
}

void uart_tx_vprintf(const char *const p_prefix, const char *const p_suffix,
		     const char *const p_fmt, va_list args)
{
	int len = vsnprintf(NULL, 0, p_fmt, args);
	if (len < 0) {
		LOG_ERR("%s: Failed to calculate string length", __func__);
		return;
	}
	len += strlen(p_prefix) + strlen(p_suffix);
	len += 1; // for null-terminator
	struct uart_tx_data_t *p_tx = uart_tx_data_alloc(len, false);
	if (NULL == p_tx) {
		TLOG_ERR("%s: Not able to allocate buffer for sending %u bytes: fmt=%.*s", __func__,
			 len, len, p_fmt);
		return;
	}
	int offset = 0;
	offset += snprintf(&p_tx->data[offset], len - offset, "%s", p_prefix);
	offset += vsnprintf(&p_tx->data[offset], len - offset, p_fmt, args);
	(void)snprintf(&p_tx->data[offset], len - offset, "%s", p_suffix);

	p_tx->len -= 1; // remove null-terminator

	uart_tx_write(p_tx);
}

void uart_tx_printf(const char *const p_prefix, const char *const p_suffix, const char *const p_fmt,
		    ...)
{
	va_list args;
	va_start(args, p_fmt);
	uart_tx_vprintf(p_prefix, p_suffix, p_fmt, args);
	va_end(args);
}

void uart_tx_vprintln(const char *const p_prefix, const char *const p_fmt, va_list args)
{
	uart_tx_vprintf(p_prefix, "\r\n", p_fmt, args);
}

void uart_tx_println(const char *const p_prefix, const char *const p_fmt, ...)
{
	va_list args;
	va_start(args, p_fmt);
	uart_tx_vprintln(p_prefix, p_fmt, args);
	va_end(args);
}

bool uart_tx_writeln_buf_binary(const uint8_t *const p_data, const uint16_t len)
{
	if (0 == len) {
		TLOG_ERR("Empty data buffer");
		return false;
	}
	if (len > 255) {
		TLOG_ERR("Buffer length %u > 255", len);
		return false;
	}
	const size_t framed_buf_len = len + 5;
	if (framed_buf_len > MAX_UART_BUF_SIZE) {
		TLOG_ERR("Framed buffer length %u > %u", framed_buf_len, MAX_UART_BUF_SIZE);
		return false;
	}
	struct uart_tx_data_t *p_tx = uart_tx_data_alloc(framed_buf_len, false);
	if (NULL == p_tx) {
		LOG_ERR("Not able to allocate UART send data buffer %u bytes", framed_buf_len);
		return false;
	}
	uint8_t checksum = 0;
	for (uint16_t i = 0; i < len; ++i) {
		checksum += p_data[i];
	}
	uint16_t offset = 0;
	p_tx->data[offset++] = '$';
	p_tx->data[offset++] = (uint8_t)len;
	memcpy(&p_tx->data[offset], p_data, len);
	offset += len;
	p_tx->data[offset++] = checksum;
	p_tx->data[offset++] = 0x0D;
	p_tx->data[offset++] = 0x0A;

	LOG_HEXDUMP_DBG(p_tx->data, p_tx->len, "UART TX: Put to FIFO:");

	uart_tx_write(p_tx);
	return true;
}
