ifneq ($(KERNELRELEASE),)
obj-m := camera_broker_video.o
ccflags-y += -I$(src)/../include
else
KDIR ?= /lib/modules/$(shell uname -r)/build
LLVM ?= 1
MO ?=
W ?= 1
DRIVER := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
.PHONY: all clean test
all:
	$(MAKE) -C $(KDIR) M=$(DRIVER) LLVM=$(LLVM) $(if $(MO),MO=$(abspath $(MO))) W=$(W) modules
clean:
	$(MAKE) -C $(KDIR) M=$(DRIVER) LLVM=$(LLVM) $(if $(MO),MO=$(abspath $(MO))) clean
	rm -f $(DRIVER)/tests/abi_layout $(DRIVER)/tests/descriptor $(DRIVER)/tests/abi_layout32 $(DRIVER)/tests/live_stream $(DRIVER)/tests/live_rpc
	rm -f $(DRIVER)/tests/live_stream32 $(DRIVER)/tests/live_rpc32
test:
	$(CC) -std=c11 -Wall -Wextra -Werror -I$(DRIVER)/../include $(DRIVER)/tests/abi_layout.c -o $(DRIVER)/tests/abi_layout
	$(DRIVER)/tests/abi_layout
	$(CC) -std=c11 -Wall -Wextra -Werror -I$(DRIVER)/../include $(DRIVER)/tests/descriptor.c -o $(DRIVER)/tests/descriptor
	$(DRIVER)/tests/descriptor
	python3 $(DRIVER)/tests/vb2_contract.py
	python3 $(DRIVER)/tests/control_commit.py
	python3 $(DRIVER)/tests/menu_config.py
	$(CC) -std=c11 -Wall -Wextra -Werror -pthread -I$(DRIVER)/../include $(DRIVER)/tests/live_stream.c -o $(DRIVER)/tests/live_stream
	$(CC) -std=c11 -Wall -Wextra -Werror -pthread -I$(DRIVER)/../include $(DRIVER)/tests/live_rpc.c -o $(DRIVER)/tests/live_rpc
endif