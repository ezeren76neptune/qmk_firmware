// Copyright 2026 QMK
// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

/* One tick per millisecond. At any other rate QMK's timers need 64-bit
 * multiplication and division, 640 bytes of the 16 KiB. The matrix scan must
 * not wait by sleeping then: see matrix_output_unselect_delay() in stock.c. */
#define CH_CFG_ST_FREQUENCY 1000

#include_next <chconf.h>
