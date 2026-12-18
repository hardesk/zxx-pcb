.DEFAULT_GOAL := help

PROJECT       := rp2350_driver
BUILD_DIR     ?= derived/drv_rel
BUILD_TYPE    ?= Release
BUS_MODE      ?= ASYNC
# The external CPU clock is independent of the bus service backend.
# The early-request async guard is qualified at 5 MHz on the attached FPGA.
Z80_CLOCK_HZ  ?= 4000000
# RP2350 system clock (300 MHz halves bus reply latency; see tests/bus_speed_20261008.md).
# Above 150 MHz, main() raises VREG and slows flash SCK. Use 150000 for stock speed.
RP_SYS_CLOCK_KHZ ?= 300000
# ON for TV80-like chips that break Zilog bus timing (z80_bus_async_nonconforming.pio).
NONCONFORMING_CORE ?= OFF

CMAKE         ?= cmake
PYTHON        ?= python3
OPENOCD       ?= /opt/openocd-master/bin/openocd
TELNET        ?= telnet
NC            ?= nc

OPENOCD_HOST  ?= 127.0.0.1
SWD_SPEED     ?= 5000
MONITOR_PORT  ?= 4444
RTT_PORT      ?= 9090
KEYBOARD_PORT ?= 9091
TAPE_PORT     ?= 9092
TAP_FILE      ?=
DISK_FILE     ?=
DRIVE         ?= A
BENCHMARK_OUTPUT ?= derived/bus_benchmarks/latest.json

ELF           := $(BUILD_DIR)/$(PROJECT).elf
BIN           := $(BUILD_DIR)/$(PROJECT).bin
HEX           := $(BUILD_DIR)/$(PROJECT).hex

FLASH_CFG     := $(CURDIR)/weact-openocd.cfg
RTT_CFG       := $(CURDIR)/rtt.cfg

CMAKE_CONFIG_ARGS := \
	-DCMAKE_BUILD_TYPE=$(BUILD_TYPE) \
	-DZ80_BUS_MODE=$(BUS_MODE)

CMAKE_CONFIG_ARGS += -DZ80_CLOCK_HZ=$(Z80_CLOCK_HZ)
CMAKE_CONFIG_ARGS += -DRP_SYS_CLOCK_KHZ=$(RP_SYS_CLOCK_KHZ)
CMAKE_CONFIG_ARGS += -DZ80_NONCONFORMING_CORE=$(NONCONFORMING_CORE)

ifneq ($(strip $(PICO_SDK_PATH)),)
CMAKE_CONFIG_ARGS += -DPICO_SDK_PATH=$(PICO_SDK_PATH)
endif

.PHONY: help configure build artifacts elf bin hex flash flash-bin \
	openocd monitor rtt host keyboard tape media disk rtt1 rtt2 test-async-pio test-disk test-bus-benchmarks

help:
	@printf '%s\n' \
		'make build                 Configure and build ELF/BIN/HEX' \
		'make flash                 Build and program ELF through WeAct CMSIS-DAP' \
		'make flash-bin             Build and program the raw BIN at XIP base' \
		'make openocd               Attach OpenOCD + RTT channels 0/1/2 without reset' \
		'make monitor               Connect to the OpenOCD command monitor' \
		'make rtt                   Connect to RTT channel 0' \
		'make host                  Keyboard window (RTT 1) + tape/disk prompt (RTT 2), tools/zx_host.py' \
		'make keyboard              Keyboard window only (alias: rtt1)' \
		'make media                 Tape + disk prompt only (aliases: tape, rtt2)' \
		'make tape TAP_FILE=game.tap Upload and arm a TAP file' \
		'make disk DISK_FILE=x.trd  Mount a TRD/SCL image (DRIVE=A..D, default A)' \
		'make test-async-pio        Test the active asynchronous WAIT driver' \
		'make test-disk             TR-DOS disk store, WD1793 and real-ROM boot/SAVE tests' \
		'make test-bus-benchmarks   RAM/IO workloads on matching flashed firmware; requires local OpenOCD' \
		'' \
		'Useful overrides:' \
		'  BUS_MODE=MANUAL|(ASYNC)|FROZEN  BUILD_TYPE=(Release)|Debug' \
		'  Z80_CLOCK_HZ=5000000 (all modes; overrides cached clock)' \
		'  NONCONFORMING_CORE=(OFF)|ON (TV80-like chips: late write data, raw WAIT; ASYNC only)' \
		'  BUILD_DIR=($(BUILD_DIR))  PICO_SDK_PATH=...  OPENOCD=...  PYTHON=...' \
		'  OPENOCD_HOST=...  RTT_PORT=9090  KEYBOARD_PORT=9091  TAPE_PORT=9092' \
		'  SWD_SPEED=5000 (kHz; try 1000 for connection troubleshooting)' \
		'' \
		'Run openocd and host in separate terminals. quit (or Ctrl-C) at the zx> prompt closes both.'

configure:
	$(CMAKE) -S . -B "$(BUILD_DIR)" $(CMAKE_CONFIG_ARGS)

build: configure
	$(CMAKE) --build "$(BUILD_DIR)" --target "$(PROJECT)" --parallel

artifacts: build
	@printf 'ELF: %s\nBIN: %s\nHEX: %s\n' "$(ELF)" "$(BIN)" "$(HEX)"

elf: build
	@printf '%s\n' "$(ELF)"

bin: build
	@printf '%s\n' "$(BIN)"

hex: build
	@printf '%s\n' "$(HEX)"

flash: build
	$(OPENOCD) -c "set ELF {$(abspath $(ELF))}" -f "$(FLASH_CFG)"

flash-bin: build
	$(OPENOCD) -c "set BIN {$(abspath $(BIN))}" -f "$(FLASH_CFG)"

# Keep this process in the foreground. Run RTT clients from other terminals.
openocd:
	$(OPENOCD) \
		-f interface/cmsis-dap.cfg \
		-f target/rp2350.cfg \
		-c "set SWD_SPEED $(SWD_SPEED)" \
		-c "set RTT_PORT $(RTT_PORT)" \
		-c "set KEYBOARD_PORT $(KEYBOARD_PORT)" \
		-c "set TAPE_PORT $(TAPE_PORT)" \
		-f "$(RTT_CFG)"

monitor:
	$(TELNET) "$(OPENOCD_HOST)" "$(MONITOR_PORT)"

# OpenOCD's RTT server is raw TCP, so netcat is preferable to Telnet here.
rtt:
	$(NC) "$(OPENOCD_HOST)" "$(RTT_PORT)"

# Channels 1 and 2 carry framed messages, so use their protocol-aware clients.
HOST_TOOL     = $(PYTHON) tools/zx_host.py --host "$(OPENOCD_HOST)" --keyboard-port "$(KEYBOARD_PORT)" --media-port "$(TAPE_PORT)"

host:
	$(HOST_TOOL)

keyboard rtt1:
	$(HOST_TOOL) --keyboard-only

media tape rtt2:
	$(HOST_TOOL) --media-only $(if $(strip $(TAP_FILE)),tape "$(TAP_FILE)")

disk:
	$(if $(strip $(DISK_FILE)),,$(error Set DISK_FILE=image.trd|scl))
	$(HOST_TOOL) --media-only disk "$(DISK_FILE)" $(DRIVE)

test-disk:
	$(PYTHON) tests/test_disk.py

test-async-pio:
	$(PYTHON) tests/test_wait_manual_pio.py
	$(PYTHON) tests/test_high_wait_pio.py
	$(PYTHON) tests/test_nonconforming_pio.py

test-bus-benchmarks:
	$(PYTHON) tests/run_bus_benchmarks.py "$(BENCHMARK_OUTPUT)" --elf "$(ELF)" --z80-hz $(Z80_CLOCK_HZ)
