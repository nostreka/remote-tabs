CC ?= cc
CFLAGS ?= -O3 -Wall -Wextra -Werror

# A PNG-only build works without pkg-config or libjxl.
JXL_LIBS := $(shell pkg-config --libs 'libjxl >= 0.11' 2>/dev/null)
ifneq ($(JXL_LIBS),)
CPPFLAGS += -DHAVE_JXL $(shell pkg-config --cflags libjxl)
endif

remote_tabs/libpixels.so: remote_tabs/pixels.c Makefile
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=c11 -fPIC -shared $< -o $@ -ldeflate $(JXL_LIBS)

.PHONY: test bench
test: remote_tabs/libpixels.so
	python3 -m unittest discover -s tests -v

bench: remote_tabs/libpixels.so
	python3 -m bench.measure
