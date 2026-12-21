CC ?= cc
CFLAGS ?= -O3 -Wall -Wextra -Werror

remote_tabs/libpixels.so: remote_tabs/pixels.c
	$(CC) $(CFLAGS) -std=c11 -fPIC -shared $< -o $@ -ldeflate

.PHONY: test bench
test: remote_tabs/libpixels.so
	python3 -m unittest discover -s tests -v

bench: remote_tabs/libpixels.so
	python3 -m bench.measure
