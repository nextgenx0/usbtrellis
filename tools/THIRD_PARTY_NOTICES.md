<!-- SPDX-License-Identifier: GPL-3.0-or-later -->
<!-- Copyright (c) 2026 usbtrellis contributors -->
# Third-party notices for libusb-win32 and tools/

`drive.py` and `usb_activate.py` are GPL-3.0-or-later (`LICENSE`). When frozen for the test kit they
also contain CPython and the PyInstaller bootloader (see `testkit/LICENCES.txt`). This file covers what else they use.
The helper's USB relay (`usbtrellis/usb/`) uses the same `libusb0.dll`; the Windows helper bundle ships this file
as `THIRD_PARTY_NOTICES-libusb-win32.md` next to `usbtrellis-helper.exe`, `libusb0.dll` and
`libusb-win32-COPYING_LGPL.txt`.

## libusb-win32 1.4.0.2: libusb0.dll (used by usb_activate.py and the helper's USB relay)

- Project: https://github.com/mcuee/libusb-win32 (maintainers Peter Dons Tychsen, Xiaofan Chen).
- Shipped: only `libusb0.dll` (x64), unmodified, from the official release asset
  https://github.com/mcuee/libusb-win32/releases/download/release_1.4.0.2/libusb-win32-bin-1.4.0.2.zip, member
  `bin/amd64/libusb0.dll`. Hashes: `packaging/libusb-win32.lock`. `usb_activate` and the helper load it at run
  time (ctypes, by absolute path); it is not compiled or linked into anything, and it can be replaced by another
  build (`usb_activate --dll PATH`; for the helper, replace the file next to `usbtrellis-helper.exe`).
- Not shipped and not installed: the kernel driver `libusb0.sys` (GPL), its INF/catalog and the filter installer.
  `usb_activate` and the relay only work where some other program has already attached `libusb0.sys` to the phone.
- Corresponding source of this release: tag `release_1.4.0.2`, commit 0987f983a89e5e60d3c2db2af46564239c1b0d37,
  https://github.com/mcuee/libusb-win32/tree/release_1.4.0.2. Whoever gave you the kit must also provide it
  on request for at least three years from the date you received the kit.
- Licence statement, `installer_license.txt` in the release zip (verbatim):

```
Copyright (c) 2002-2004 Stephan Meyer, <ste_meyer@web.de>
Copyright (c) 2000-2004 Johannes Erdfelt, <johannes@erdfelt.com>
Copyright (c) 2000-2004 Thomas Sailer, <sailer@ife.ee.ethz.ch>
Copyright (c) 2010 Travis Robinson, <libusbdotnet@gmail.com>

This software is distributed under the following licenses:
Driver:      GNU General Public License (GPL)
Library, Test Files, Installer:    GNU Lesser General Public License (LGPL)
```

- Library source headers (e.g. `include/lusb0_usb.h`, "Copyright (C) 2017-2024 Peter Dons Tychsen"): "This library
  is free software; you can redistribute it and/or modify it under the terms of the GNU Lesser General Public
  License as published by the Free Software Foundation; either version 2 of the License, or (at your option) any
  later version." The release ships the LGPL version 3 text, reproduced below from `COPYING_LGPL.txt` in the zip
  (LGPL-3.0 incorporates GPL-3.0, whose text is `LICENSE`).

```
                   GNU LESSER GENERAL PUBLIC LICENSE
                       Version 3, 29 June 2007

 Copyright (C) 2007 Free Software Foundation, Inc. <http://fsf.org/>
 Everyone is permitted to copy and distribute verbatim copies
 of this license document, but changing it is not allowed.


  This version of the GNU Lesser General Public License incorporates
the terms and conditions of version 3 of the GNU General Public
License, supplemented by the additional permissions listed below.

  0. Additional Definitions.

  As used herein, "this License" refers to version 3 of the GNU Lesser
General Public License, and the "GNU GPL" refers to version 3 of the GNU
General Public License.

  "The Library" refers to a covered work governed by this License,
other than an Application or a Combined Work as defined below.

  An "Application" is any work that makes use of an interface provided
by the Library, but which is not otherwise based on the Library.
Defining a subclass of a class defined by the Library is deemed a mode
of using an interface provided by the Library.

  A "Combined Work" is a work produced by combining or linking an
Application with the Library.  The particular version of the Library
with which the Combined Work was made is also called the "Linked
Version".

  The "Minimal Corresponding Source" for a Combined Work means the
Corresponding Source for the Combined Work, excluding any source code
for portions of the Combined Work that, considered in isolation, are
based on the Application, and not on the Linked Version.

  The "Corresponding Application Code" for a Combined Work means the
object code and/or source code for the Application, including any data
and utility programs needed for reproducing the Combined Work from the
Application, but excluding the System Libraries of the Combined Work.

  1. Exception to Section 3 of the GNU GPL.

  You may convey a covered work under sections 3 and 4 of this License
without being bound by section 3 of the GNU GPL.

  2. Conveying Modified Versions.

  If you modify a copy of the Library, and, in your modifications, a
facility refers to a function or data to be supplied by an Application
that uses the facility (other than as an argument passed when the
facility is invoked), then you may convey a copy of the modified
version:

   a) under this License, provided that you make a good faith effort to
   ensure that, in the event an Application does not supply the
   function or data, the facility still operates, and performs
   whatever part of its purpose remains meaningful, or

   b) under the GNU GPL, with none of the additional permissions of
   this License applicable to that copy.

  3. Object Code Incorporating Material from Library Header Files.

  The object code form of an Application may incorporate material from
a header file that is part of the Library.  You may convey such object
code under terms of your choice, provided that, if the incorporated
material is not limited to numerical parameters, data structure
layouts and accessors, or small macros, inline functions and templates
(ten or fewer lines in length), you do both of the following:

   a) Give prominent notice with each copy of the object code that the
   Library is used in it and that the Library and its use are
   covered by this License.

   b) Accompany the object code with a copy of the GNU GPL and this license
   document.

  4. Combined Works.

  You may convey a Combined Work under terms of your choice that,
taken together, effectively do not restrict modification of the
portions of the Library contained in the Combined Work and reverse
engineering for debugging such modifications, if you also do each of
the following:

   a) Give prominent notice with each copy of the Combined Work that
   the Library is used in it and that the Library and its use are
   covered by this License.

   b) Accompany the Combined Work with a copy of the GNU GPL and this license
   document.

   c) For a Combined Work that displays copyright notices during
   execution, include the copyright notice for the Library among
   these notices, as well as a reference directing the user to the
   copies of the GNU GPL and this license document.

   d) Do one of the following:

       0) Convey the Minimal Corresponding Source under the terms of this
       License, and the Corresponding Application Code in a form
       suitable for, and under terms that permit, the user to
       recombine or relink the Application with a modified version of
       the Linked Version to produce a modified Combined Work, in the
       manner specified by section 6 of the GNU GPL for conveying
       Corresponding Source.

       1) Use a suitable shared library mechanism for linking with the
       Library.  A suitable mechanism is one that (a) uses at run time
       a copy of the Library already present on the user's computer
       system, and (b) will operate properly with a modified version
       of the Library that is interface-compatible with the Linked
       Version.

   e) Provide Installation Information, but only if you would otherwise
   be required to provide such information under section 6 of the
   GNU GPL, and only to the extent that such information is
   necessary to install and execute a modified version of the
   Combined Work produced by recombining or relinking the
   Application with a modified version of the Linked Version. (If
   you use option 4d0, the Installation Information must accompany
   the Minimal Corresponding Source and Corresponding Application
   Code. If you use option 4d1, you must provide the Installation
   Information in the manner specified by section 6 of the GNU GPL
   for conveying Corresponding Source.)

  5. Combined Libraries.

  You may place library facilities that are a work based on the
Library side by side in a single library together with other library
facilities that are not Applications and are not covered by this
License, and convey such a combined library under terms of your
choice, if you do both of the following:

   a) Accompany the combined library with a copy of the same work based
   on the Library, uncombined with any other library facilities,
   conveyed under the terms of this License.

   b) Give prominent notice with the combined library that part of it
   is a work based on the Library, and explaining where to find the
   accompanying uncombined form of the same work.

  6. Revised Versions of the GNU Lesser General Public License.

  The Free Software Foundation may publish revised and/or new versions
of the GNU Lesser General Public License from time to time. Such new
versions will be similar in spirit to the present version, but may
differ in detail to address new problems or concerns.

  Each version is given a distinguishing version number. If the
Library as you received it specifies that a certain numbered version
of the GNU Lesser General Public License "or any later version"
applies to it, you have the option of following the terms and
conditions either of that published version or of any later version
published by the Free Software Foundation. If the Library as you
received it does not specify a version number of the GNU Lesser
General Public License, you may choose any version of the GNU Lesser
General Public License ever published by the Free Software Foundation.

  If the Library as you received it specifies that a proxy can decide
whether future versions of the GNU Lesser General Public License shall
apply, that proxy's public statement of acceptance of any version is
permanent authorization for you to choose that version for the
Library.
```

## quicktime_video_hack (knowledge only, no code)

- https://github.com/danielpaulus/quicktime_video_hack, commit d81396e2e7758d98c2a594853b64f98b54a8a871, MIT
  licence, Copyright (c) 2019 danielpaulus.
- `usb_activate.py` and the helper's `usb.activate` send the capture enable/disable control request whose values
  (0x40, 0x52, wValue 0, wIndex 2 or 0, no data) are documented in its `screencapture/activator.go`; the relay's
  default interface class/subclass (0xFF/0x2A) comes from its `screencapture/usbadapter.go`. No code from it is
  included.
