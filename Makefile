CC ?= cc
CFLAGS ?= -O3 -Wall -Wextra -Werror

# A PNG-only build works without pkg-config or libjxl.
JXL_LIBS := $(shell pkg-config --libs 'libjxl >= 0.11' 2>/dev/null)
ifneq ($(JXL_LIBS),)
CPPFLAGS += -DHAVE_JXL $(shell pkg-config --cflags libjxl)
endif

LIBRARIES := remote_tabs/libpixels.so
ifeq ($(shell uname -sm),Linux x86_64)
LIBRARIES += remote_tabs/libconfine.so
endif

.PHONY: all test test-latency bench
all: $(LIBRARIES)

remote_tabs/libpixels.so: remote_tabs/pixels.c Makefile
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=c11 -fPIC -shared $< -o $@ -ldeflate $(JXL_LIBS)

remote_tabs/libconfine.so: remote_tabs/confine.c Makefile
	$(CC) $(CFLAGS) -std=gnu11 -fPIC -shared $< -o $@ -ldl

test: $(LIBRARIES)
	python3 -m unittest discover -s tests -v

test-latency: $(LIBRARIES)
	PYTHONPATH=tests CHECK_LATENCY=1 python3 -m unittest -v \
		test_home.HomeTest.test_drawing test_home.HomeTest.test_changes_after_navigation \
		test_kept.KeptFields.test_many_fields

bench: $(LIBRARIES)
	python3 -m bench.measure
