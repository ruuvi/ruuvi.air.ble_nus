/**
 * @copyright Ruuvi Innovations Ltd, license BSD-3-Clause.
 */

#if !defined(CENTRAL_UART_COMMON_H)
#define CENTRAL_UART_COMMON_H

#include <stdint.h>
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

#define LED_STATUS1 DK_LED1
#define LED_STATUS2 DK_LED2

#define MAX_UART_BUF_SIZE (255)
_Static_assert(MAX_UART_BUF_SIZE <= 255);

typedef struct uart_rx_data_t {
	void *fifo_reserved;
	uint16_t len;
	uint8_t data[MAX_UART_BUF_SIZE];
} uart_rx_data_t;

typedef struct uart_rx_fifo_data_t {
	void *fifo_reserved;
	uint16_t len;
	uint8_t data[];
} uart_rx_fifo_data_t;

typedef enum relaying_mode_e {
	RELAYING_MODE_UART_HEX = 0,
	RELAYING_MODE_UART_BINARY = 1,
	RELAYING_MODE_RTT = 2,
} relaying_mode_e;

bool write_buf_to_nus(const uint8_t *p_data, const uint16_t len);

bool connect_ble_nus(const uint8_t *const p_mac);

bool disconnect_ble_nus(void);

bool scan_ble_nus_start(const bool flag_scan_ruuvi);

bool scan_ble_nus_stop(void);

bool write_buf_to_nus(const uint8_t *const p_data, const uint16_t len);

relaying_mode_e get_relaying_mode(void);

#ifdef __cplusplus
}
#endif

#endif // CENTRAL_UART_COMMON_H
