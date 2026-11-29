# Cinnamon Energy Extension

NAME      := cinnamon-energy-extension
VERSION   := 1.1.1
DESTDIR   ?=
PREFIX    ?= /usr
LIBDIR    := $(PREFIX)/lib/$(NAME)
LOCALEDIR := $(PREFIX)/share/locale
SCHEMADIR := $(PREFIX)/share/glib-2.0/schemas
CS_MODULE := /usr/share/cinnamon/cinnamon-settings/modules/cs_power.py
DOMAIN    := $(NAME)

LANGUAGES := $(basename $(notdir $(wildcard po/*.po)))
MO_FILES  := $(foreach l,$(LANGUAGES),build/locale/$(l)/LC_MESSAGES/$(DOMAIN).mo)

.PHONY: all pot install uninstall deb clean

all: $(MO_FILES)

build/locale/%/LC_MESSAGES/$(DOMAIN).mo: po/%.po
	mkdir -p $(dir $@)
	msgfmt -c -o $@ $<

pot:
	xgettext --language=Python --keyword=_ --keyword=N_ --from-code=UTF-8 \
		--package-name=$(NAME) --package-version=$(VERSION) \
		-o po/$(NAME).pot src/cinnamon_energy/*.py
	for po in po/*.po; do msgmerge --update --backup=none $$po po/$(NAME).pot; done

# Installs the files only. The divert of cs_power.py, schema compilation and
# udev reload are done by the .deb maintainer scripts - use "make deb".
install: all
	install -d $(DESTDIR)$(LIBDIR)/cinnamon_energy
	install -m 644 src/cinnamon_energy/*.py $(DESTDIR)$(LIBDIR)/cinnamon_energy/
	install -m 755 src/bin/cinnamon-energy-daemon $(DESTDIR)$(LIBDIR)/cinnamon-energy-daemon
	install -D -m 644 src/cs_power.py $(DESTDIR)$(CS_MODULE)
	install -D -m 644 data/io.github.soulinfernode.cinnamon-energy.gschema.xml \
		$(DESTDIR)$(SCHEMADIR)/io.github.soulinfernode.cinnamon-energy.gschema.xml
	install -D -m 644 data/cinnamon-energy-daemon.desktop \
		$(DESTDIR)/etc/xdg/autostart/cinnamon-energy-daemon.desktop
	install -D -m 644 data/60-cinnamon-energy-i2c.rules \
		$(DESTDIR)$(PREFIX)/lib/udev/rules.d/60-cinnamon-energy-i2c.rules
	install -D -m 644 data/cinnamon-energy-extension.conf \
		$(DESTDIR)$(PREFIX)/lib/modules-load.d/cinnamon-energy-extension.conf
	for l in $(LANGUAGES); do \
		install -D -m 644 build/locale/$$l/LC_MESSAGES/$(DOMAIN).mo \
			$(DESTDIR)$(LOCALEDIR)/$$l/LC_MESSAGES/$(DOMAIN).mo; \
	done
	install -D -m 644 README.md $(DESTDIR)$(PREFIX)/share/doc/$(NAME)/README.md
	install -D -m 644 README.de.md $(DESTDIR)$(PREFIX)/share/doc/$(NAME)/README.de.md
	install -D -m 644 LICENSE $(DESTDIR)$(PREFIX)/share/doc/$(NAME)/copyright

deb: all
	./packaging/build-deb.sh $(VERSION)

clean:
	rm -rf build
