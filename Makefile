CC ?= cc
CFLAGS ?= -O3 -Wall -Wextra -Werror

remote_tabs/libpixels.so: remote_tabs/pixels.c
	$(CC) $(CFLAGS) -std=c11 -fPIC -shared $< -o $@ -ldeflate

.PHONY: test
test: remote_tabs/libpixels.so
	python3 -m unittest discover -s tests -v
