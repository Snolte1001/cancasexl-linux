obj-m += cancasexl.o
# Development builds only: make XL_TEST=1 adds the fault injection that
# tools/recovery_test.py uses (module parameter test_fault).
ifeq ($(XL_TEST),1)
ccflags-y += -DXL_TEST
endif
KDIR ?= /lib/modules/$(shell uname -r)/build
all:
	$(MAKE) -C $(KDIR) M=$(CURDIR) modules
clean:
	$(MAKE) -C $(KDIR) M=$(CURDIR) clean
