# QMK lives at 0x1000-0x4FFF behind Razer's bootloader: 16 KiB of flash.
MCU_LDSCRIPT = LPC11U13_razer_bootloader

# Features the default keymaps do not use, off to stay inside 16 KiB.
MAGIC_ENABLE = no
SPACE_CADET_ENABLE = no
GRAVE_ESC_ENABLE = no
BOOTMAGIC_ENABLE = no # keyboard.json has it off too, but ../info.json wins; key 01 at plug-in is the bootloader's
# in stock.c, with the saved keymaps
EEPROM_DRIVER = custom
# makes room in RAM for a saved keymap
USE_PROCESS_STACKSIZE = 0x3C0
# With -Os these optimisations still make this firmware 144 bytes larger.
OPT_DEFS += -fno-move-loop-invariants -fno-tree-dominator-opts -fno-tree-loop-im
