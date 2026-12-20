################################################################################
# dvgrab
################################################################################
# computerequipmentgroup/dvgrab, our fork of rpster/dvgrab (3.7.0), which adds
# DVCPRO50/DVCPRO HD capture via raw isochronous receive and the HDV fixes for
# firewire-core. Pinned to a commit; bump DVGRAB_VERSION to update.
DVGRAB_VERSION = a1a77759da2c55dd7e1a8e753d96107506afde80
DVGRAB_SITE = https://github.com/computerequipmentgroup/dvgrab.git
DVGRAB_SITE_METHOD = git
DVGRAB_LICENSE = GPL-2.0+
DVGRAB_LICENSE_FILES = COPYING
# The repository has no generated configure script (upstream runs autoreconf -fi).
DVGRAB_AUTORECONF = YES
DVGRAB_DEPENDENCIES = libraw1394 libavc1394 libiec61883 libdv host-pkgconf
$(eval $(autotools-package))
