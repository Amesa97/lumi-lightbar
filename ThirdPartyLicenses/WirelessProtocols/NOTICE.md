# Wireless Peripheral Protocol Specifications & Clean-Room Notice

Lumi (`GPL-3.0-or-later`) implements multi-source wireless peripheral battery reading and Bluetooth audio routing using **clean-room implementations** built exclusively on public macOS frameworks (`IOKit`, `IOBluetooth`, `CoreBluetooth`, `CoreAudio`, `GameController`) and documented open-source hardware protocol specifications.

No binary code, decompiled logic, private assets, or proprietary resources from commercial closed-source software (such as `AirBuddy.app`, Logitech G HUB, or Razer Synapse) are used or distributed in Lumi.

---

## 1. Logitech HID++ 2.0 Protocol Reference (`0x046D`, Vendor Usage Page `0xFF00`)

Lumi's user-space HID++ 2.0 battery reader (`native/lumi_ble/wireless_hid_usb.c`) queries Logitech Lightspeed, Bolt, Unifying, and USB-wired devices via vendor-defined HID++ short (`0x10`, 7-byte) and long (`0x11`, 20-byte) reports (`0x0000` Root, `0x0005` Device Name, `0x1004` Unified Battery, `0x1000` Battery Status, `0x1001` Battery Voltage, and receiver pairing registers).

Protocol register definitions and lithium-polymer voltage discharge curve conventions were referenced from:

- **Solaar** — Linux device manager for Logitech receivers and devices
  - Repository: https://github.com/pwr-Solaar/Solaar
  - License: `GPL-2.0-or-later` (compatible with Lumi's `GPL-3.0-or-later` license)
  - Copyright (c) Daniel Pavel and Solaar contributors

- **libratbag** — Gaming mouse configuration library (`hidpp20` specification notes)
  - Repository: https://github.com/libratbag/libratbag
  - License: `MIT`
  - Copyright (c) Red Hat, Inc. and libratbag contributors

---

## 2. Razer USB Control Transfer Battery Protocol Reference (`0x1532`)

Lumi's user-space Razer HyperSpeed / HyperPolling / USB battery reader (`native/lumi_ble/wireless_hid_usb.c`) communicates via standard 90-byte USB Control Transfers (`HID_REQ_SET_REPORT 0x09` / `HID_REQ_GET_REPORT 0x01`, Command Class `0x07`, Command IDs `0x80` Get Battery Level and `0x84` Get Charging Status, with XOR CRC over bytes `2..87`).

Protocol packet structure and command identifiers were referenced from:

- **OpenRazer** — Open-source driver and user-space daemon for Razer peripherals
  - Repository: https://github.com/openrazer/openrazer
  - License: `GPL-2.0-or-later` (compatible with Lumi's `GPL-3.0-or-later` license)
  - Copyright (c) Terry Cain, Luca Weiss, and OpenRazer contributors
