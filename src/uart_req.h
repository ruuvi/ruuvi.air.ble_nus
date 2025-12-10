/**
 * @copyright Ruuvi Innovations Ltd, license BSD-3-Clause.
 */

#ifndef UART_REQ_H
#define UART_REQ_H

#include <stdint.h>
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

void uart_req_handle_char(const char ch);

void print_welcome_msg_on_bootup(void);

#ifdef __cplusplus
}
#endif

#endif // UART_REQ_H
