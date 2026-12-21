# Changelog

All notable changes to UniFi Sonar. Versions follow [semantic versioning](https://semver.org).

## 1.19.1 – 2026-12-21

### Security
- **Please update.** Anyone who could reach Sonar on your network could skip the login by sending a forged Host header, and read your network overview or call other parts of the API. The cause is a vulnerability in Starlette, the web framework Sonar uses (CVE-2026-48710). Starlette and FastAPI are updated, which also fixes six other known vulnerabilities in Starlette.
- Sonar's own login check no longer relies on that part of the framework, and requests with an invalid Host header are refused.

## 1.19.0 – 2026-12-04

### Added
- **Several sites on one controller.** If your UniFi controller has more than one site, Sonar can now watch them all from one install. Tick the extra sites under Settings → Sites; each site gets its own overview, issues, history, channel plan, usage and timeline, and you switch between them at the top left. Notifications say which site they are about, and a link in a notification opens the right site. If the whole controller is unreachable you get one message, not one per site.
- The site Sonar itself is in stays the main site. The DNS filter, the port check and Shodan lookup, "This device", Home Assistant and the controller backups only work there, because only in that network can Sonar reach the devices itself. On other sites those parts are hidden.
- With a single site nothing changes: same database, same addresses, no switcher.
- Each site sends its own notifications and daily summary. Saving the list of sites restarts polling for all sites.

- **Sites without a UniFi gateway.** A site where your own router or firewall does the routing, with only switches and access points in UniFi, is watched like any other: devices, Wi-Fi, clients, channels, issues and the network map. Sonar no longer reports "internet is down" there, skips the checks that need a gateway (port forwards, VPN, firewall, DNS leaks, outages) and stops asking UniFi for traffic it doesn't have. The Internet and World pages and the Security page explain why they are empty. This also applies to a single-site install without a UniFi gateway.

## 1.18.0 – 2026-12-04

### Changed
- **One failing part no longer stops the whole dashboard.** Every check and every side task of a poll (schedules, vulnerability check, DNS filter, usage, backups) now runs on its own. If one hits a bug, the rest carries on and the dashboard keeps updating; before, a single error (such as the channel `auto` in 1.16.1) left the dashboard without readings. Sonar shows the failing part as an issue, and the issues that part raised earlier stay as they were instead of flapping to resolved.
- **The dashboard no longer freezes during a poll.** Working out the issues blocked the server for a moment every minute (about 1.6 s on a network with 9 devices and 70 clients, growing with history). The checks now run next to the web server, reuse the database answers for the second language, and read only the recent rows instead of whole tables.
- **Ports without a link are no longer stored every minute.** They made up most of the port history and were never used. The database stops growing by those rows; existing ones disappear with the normal retention.
- **Plain connection errors.** When the controller can't be read, Sonar now says why in normal words (the key is rejected, the controller doesn't answer, it is restarting) instead of a raw technical error, and a notification about a bug in Sonar no longer claims the controller is unreachable.
- Tests run automatically on GitHub for every push.

### Fixed
- **One hiccup no longer puts Sonar on the limited API for five minutes.** A single failed call to the extended UniFi API made Sonar fall back to the official API, which has no signal, channels or utilisation. That left a gap in the radio history, and the timeline showed every device as "updated to" a firmware version, because the two APIs write the version differently. Sonar now only falls back after three failed polls in a row, and a change of source is no longer seen as a firmware update.
- **Network 11: usage is filled in after Sonar was off.** Sonar only fetched today and yesterday (per device: the last three hours), so days were lost if it was off longer. It now fetches what is missing, up to a week back for days and 48 hours for hours; that is how far back UniFi still gives exact figures.
- **Network 11: the month total is the sum of its days.** Over a long period UniFi also counts hours from before that period, which made the running month too high. If Sonar has every day of a month, their sum is the month total; an inflated month is corrected.
- **"Public IP address changed" behind a provider modem** now follows your real public address instead of the private address between modem and gateway.
- The demo no longer loses its recent internet outage around midnight (which also made two tests fail at that hour).

## 1.17.0 – 2026-12-04

### Added
- **Your public address behind a provider modem (double NAT).** If your gateway sits behind the modem of your provider, UniFi reports a private WAN address, so the Shodan lookup said there was nothing to look up. Sonar now takes the address UniFi itself sees from outside (the same lookup that gives your provider's name). Under Security → Vulnerabilities you can also enter your public address yourself; a manual address always wins, and leaving it empty means automatic. The page shows which address Sonar uses and where it comes from. Private and CGNAT addresses are refused.

## 1.16.1 – 2026-11-24

### Fixed
- **Polling no longer fails with `invalid literal for int() with base 10: 'auto'`.** Some radios report `auto` instead of the channel they transmit on. Since 1.15.2, an AP that had refused a channel before made every poll fail on that. A channel that isn't a number now counts as unknown, also on the channel page and in the stored channel history.
- **A new API key no longer needs the old one if UniFi rejects it.** To change the connection, Sonar asks for the current API key, so not everyone on your network can repoint it. But UniFi shows a key only once, so after it was deleted or regenerated in UniFi you were stuck. If the controller clearly rejects the stored key (401/403 from every source), a new key for the same controller is now accepted without the old one. Another controller address, switching to demo data, or an unreachable controller still require the current key.

## 1.16.0 – 2026-11-24

### Added
- **UniFi Network 11 support for usage and speed tests.** Network 11 moves its database to PostgreSQL and no longer fills the old `stat/report` reports, so internet usage, usage per device, traffic per category and the speed test history stayed empty. When those reports come back empty, Sonar now reads the new sources: the WAN total from the dashboard (per day and month), per-device traffic (per hour and day), the category of each app, and the speed test history. Network 10 and older work as before.
- On Network 11, usage per device only counts traffic UniFi tracks per app, so it can be somewhat lower than the internet total. Speed tests show the WAN name instead of the test server, which Network 11 no longer reports.

### Fixed
- **Usage never drops when the controller starts counting again.** Network 11 does not take its statistics along to the new database, so today and this month started at zero after the update. Sonar now never lowers a stored day or month total (also per device), and a month is at least the sum of the days Sonar has for it, so your history and the running month stay intact.

## 1.15.2 – 2026-11-17

### Fixed
- **Channels are no longer marked as refused too early.** An AP stays online in UniFi while it changes channel, and on a DFS channel (52–144) it first listens for radar for a minute before it may transmit, on 120–128 (weather radar) even 10 minutes. Sonar gave up after about 40 seconds, so channels that the AP took a minute later were remembered as refused and left out of the advice. Sonar now waits about 2 minutes, plus the radar listening time on DFS channels, and the progress explains the wait.
- **A refused channel counts again once the AP uses it.** If an AP ends up on a channel Sonar remembered as refused, Sonar drops it from that list by itself. Existing false refusals heal on the next round.
- If an AP falls back from a DFS channel, the progress says it probably heard radar, instead of suggesting UniFi refused the channel.

## 1.15.1 – 2026-11-17

### Fixed
- **No false "never asks your DNS filter anything" after switching DNS server.** Sonar remembered when it started following your DNS filter, but not per server, so after replacing one AdGuard or Pi-hole with another it judged a few minutes of new query log as a full day. Devices that rarely look something up, such as speakers and smart plugs, then showed up as going around your filter. Sonar now keeps the start per server and waits a full day after you add or replace one.
- **Your DNS filter itself is no longer a DNS leak.** When DHCP hands out another address (a load balancer, for example), the DNS filter's own upstream traffic over DNS or DNS-over-TLS was reported as going around your DNS server.

## 1.15.0 – 2026-11-16

### Added
- **Choose whether going around your DNS filter is an issue.** Under Settings → DNS filter you can switch off the issues about devices that use their own DNS server, DNS-over-TLS or DNS-over-HTTPS, or never ask your AdGuard or Pi-hole anything. Many Chromecasts, Android devices and cars do this by default, and not everyone minds. It's on by default, as before. When it's off these devices no longer become issues or notifications; with AdGuard or Pi-hole connected you still see them on the Security page under DNS.

## 1.14.2 – 2026-11-16

### Fixed
- **Channel advice only uses channels UniFi allows in your country.** Sonar recommended 5 GHz channel 149–165, which UniFi doesn't allow in the Netherlands and most of Europe, so applying failed with `api.err.InvalidChannel`. Sonar now asks UniFi which channels are allowed per channel width and only picks from those; the how-to section shows the allowed 80 MHz blocks for your country.
- If UniFi still refuses a channel, the progress says so in plain words, and Sonar remembers it and picks another channel for that AP.

## 1.14.1 – 2026-11-16

### Fixed
- The Wi-Fi channels page said "No APs online" and "Your channels are fine" while Sonar was temporarily on the limited official UniFi API, which doesn't pass on channels. It now says that channel data is missing and why.

## 1.14.0 – 2026-11-16

### Added
- **Wi-Fi channels page.** One place for your channel setup: which channel every access point uses now, what Sonar recommends for all your APs together, and how to set up channels well (2.4 GHz, 5 GHz, DFS, Zigbee).
  - The advice looks at all APs at once: as few APs on the same channel as possible, as few neighbouring networks as possible, and a change only when it gains enough to be worth a short Wi-Fi interruption.
  - **Apply with one button**, for all APs or one at a time. Sonar changes the APs one by one, waits until each is back online and checks that it really uses the new channel. Devices on an AP that changes drop off for 10 to 60 seconds.
  - An AP that doesn't take a channel is remembered, and Sonar picks another channel for it from then on. **Undo** puts back the channels from before Sonar's first change, including *auto*.
  - **Lock** a radio to keep it out of the advice, for example because of Zigbee or a device that only works on one channel.
  - Applying needs the extended UniFi API (an API key or a local admin), like pausing and naming devices.

### Changed
- Channel issues link to the new page instead of the device list.
- On windows narrower than 1180 pixels the top menu shows icons, with the name of the current page, so the extra page fits.

## 1.13.0 – 2026-11-15

### Changed
- **Channel advice names the channel.** Issues that told you to pick another channel (a busy or disturbed radio, 2.4 GHz outside 1, 6 and 11, an unused 2.4 GHz channel, two APs in the same 5 GHz block) now say which AP should move to which channel, and why: how many neighbouring networks it hears there, how strong, and the interference Sonar measured there before.
  - Sonar skips channels with interference it measured before, prefers channels without an AP of yours, and recommends staying put when no channel is quieter.
  - For an unused 2.4 GHz channel it picks the AP that gains the most, with a second choice in case that AP can't use the channel.
  - For a shared 5 GHz block the quietest AP stays and the other gets a free block. If none is free, Sonar looks at DFS channels and then at 40 MHz, and says so.

## 1.12.0 – 2026-11-12

### Added
- **Pi-hole as DNS filter**, next to AdGuard Home. Under Settings → DNS filter you choose the type per server; you can also mix them. Pi-hole version 6 only (its new API), with the normal password or an app password, which you need if you use 2FA. Sonar logs in once and keeps the session alive instead of logging in every minute.
  - Works with Pi-hole: what smart devices and servers look up, new-domain notifications, DNS server checks, blocking switched off, drift between two Pi-holes (local DNS records, lists, upstreams), malware and phishing blocked by a security list, and devices that skip the filter.
  - Not with Pi-hole: names for connections UniFi can't name. Pi-hole's query log doesn't keep which address belonged to a domain; with an AdGuard Home next to it, that still works.
  - If Pi-hole's privacy level hides domains or clients, Sonar says so instead of showing empty lists.
- Texts and advice name the product you use (AdGuard or Pi-hole), with the right menu path for each.

### Changed
- The settings card is now called *DNS filter*. Existing AdGuard settings keep working unchanged.
- Differences between servers are only compared between servers of the same type.

### Fixed
- A DNS server you removed in Settings kept showing up in checks until Sonar restarted.
- The DNS card on the Security page didn't refresh after putting a device in quarantine.

## 1.11.0 – 2026-11-11

### Changed
- **A lower top bar.** Everything fits on one row: 63 pixels instead of 159 on a laptop, 49 instead of 155 on a phone. The language switch now lives in Settings only (and in the setup wizard), and on narrower windows the status shows just the age of the last reading, with the source in the tooltip.
- **Phone menu at the bottom.** Overview, Issues, Clients and Security are one tap away; the other pages are under *More*. Before, five of the eight pages were hidden behind a sideways swipe.
- **Clients opens with the list.** Devices without a name and pauses moved behind tabs, each with its count, instead of sitting above the list.
- **Jump buttons on Security and Settings.** A row under the top bar takes you to each part of these long pages and shows where you are. Parts that aren't there (for example DNS without AdGuard) get no button.
- **Issues are shorter.** For info issues the advice is behind *What can you do?*; critical issues and warnings still show it right away.
- **Timeline without repetition.** A device that keeps switching between the same two access points becomes one line ("switched 113× between … since 16:52") that you can expand.

### Fixed
- Opening another page now starts at the top instead of keeping the previous page's scroll position.
- Jumping to a far-away section no longer scrolls smoothly past many screens (and could overshoot); long jumps go there directly.

## 1.10.1 – 2026-11-11

### Fixed
- **Every issue now has a way through to its details.** Issues about your whole network (vulnerability check, Ubiquiti advisories, AdGuard and DNS, firewall and segmentation, port forwards and UPnP, internet, backups, Wi-Fi channels, changing Wi-Fi addresses) had no button. They now get one that opens the right page and scrolls to the right card, which lights up briefly.
- **View finding** on the vulnerability check jumps straight to the open port that is the finding, with the device it belongs to in view.

## 1.10.0 – 2026-11-10

### Added
- **Devices without a name** on the Clients page: Sonar guesses what each one is from what it looked up in the past week (connections and AdGuard), its vendor and its hostname, and shows the evidence and how sure it is. A generic domain (Google Play, iCloud) never outweighs a known vendor with a fixed MAC address, so a Nest Hub isn't called a phone. A smart device on your main network gets a hint to move it to your IoT network.
- **Set name**: give a device a name in UniFi itself, from that list or from the new *What is this?* card in the device details. The UniFi app sees the name too.
- **Quarantine**: block a device until you release it, with the reason next to it. Offered next to malware and phishing that AdGuard blocked, on those issues and in the device details. A schedule never lets a quarantined device go, a pause can't replace it, and an issue reminds you while it lasts.
- Pause and quarantine menus, the paused list, the release question and the related issues show the device's **name, IP address and MAC address**, so you know exactly which device you block. Sonar keeps the IP address itself, because a blocked device drops out of UniFi's list.

## 1.9.0 – 2026-11-10

### Added
- **AdGuard Home integration** (optional, read-only), set up under Settings → AdGuard Home. One or more AdGuard servers, each with its own address and login.
  - **Names instead of IP addresses**: connections that UniFi can't name get the name the device looked up just before, so the World page shows `api.tuya.com` instead of an address.
  - **What your smart devices look up**: per smart device and server, the domains it uses. After a week of learning, a new domain gives a notification.
  - **DNS servers watched**: Sonar asks each DNS server a question every 2 minutes. If one stops answering, gets slow, has protection off, gets errors from its upstream, or two AdGuards are set up differently (for example a rewrite on only one), you get an issue.
  - **Malware and phishing** that AdGuard blocked, per device. Critical when the IPS stepped in for the same device too.
  - **Devices that skip AdGuard**: internet traffic but not a single DNS query, usually their own DNS server or DNS-over-HTTPS.
  - **Devices with their own DNS server**: listed separately, with whether your network redirects them to AdGuard (a NAT rule) or your firewall stops them. Queries redirected through the gateway are recognised by the gateway's LAN address.
- **Privacy**: domains are only kept for smart devices and servers. For phones, laptops and tablets Sonar only counts how much they look up, unless you change that in Settings or per device.

## 1.8.0 – 2026-11-09

### Added
- **Vulnerability check** under Security, in three steps from careful to active:
  - **Exploited flaws**: Ubiquiti's advisories are compared with your firmware and with CISA's list of flaws that are really being exploited. Those become critical.
  - **Your public address** (off by default): a daily lookup at Shodan InternetDB. Your address is then sent to Shodan. Each open port Shodan sees is matched against your port forwards, UPnP mappings and VPN servers: ports that match are fine, ports of something switched off are probably outdated (they become a finding after two weeks), and ports your controller knows nothing about are a finding. For a forwarded port you also see what else that device has open inside your network.
  - **Port check** (you start it): about 30 admin ports, slowly, only on devices from your controller. It only connects and closes, and it runs in its own process without your API key. Smart devices and guests are skipped.
- The page always shows **what was looked at and what wasn't**, so "nothing found" can't be mistaken for "all clear". UniFi OS Server has no readable version, so it says "check yourself" with the minimum safe version.
- A notification only gives the number of findings; the details stay in Sonar.
- **Review** under From own devices on the Security page now filters the blocks table to your own devices.

## 1.7.0 – 2026-11-09

### Security
- **Login is now required** for a real network. The first password needs a one-time code that is shown on the machine itself. Only the demo can run without a login. After updating, an install without a login shows that code.
- **Encrypted backups**: Sonar can write them but only open them with your password or a recovery code that you see once.
- **Controller certificate pinning**: with certificate verification off, Sonar records the certificate on first connection and refuses to send its key if it changes.
- **Sessions can be revoked**: see logged-in devices under Settings → Access and log them out. Everyone has to log in once after this update.
- **Saved MQTT passwords and webhook tokens** no longer follow a changed address.
- **Updates** only install published releases, and Python packages are checked against fixed hashes.

## 1.6.0 – 2026-11-09

### Added
- **Why was this blocked?** Click a blocked connection on the World page to see the firewall rule, region block or IPS signature that stopped it, who tried what, and whether you need to do anything.

## 1.5.0 – 2026-11-09

### Added
- **Passkeys** as an optional way to log in, next to the password. They need HTTPS and a host name.

## 1.4.0 – 2026-11-08

### Added
- **Backups of your UniFi controller**: Sonar keeps a copy of the automatic backups and can have a fresh one made every day. A warning appears when there is no recent backup.
- **Optional login** with a password, under Settings → Access.
- **Delay under load (bufferbloat)**: a grade from A+ to F during the speed test.
- **Presence in Home Assistant**: chosen devices as a `device_tracker` via MQTT.
- **Wall display**: a calm full-screen view, optionally with the globe, and a black-and-white version for e-paper.

### Fixed
- After a single failed request Sonar could stay on the limited official API until it was restarted. It now tries the richer source again every 5 minutes.

## 1.3.0 – 2026-11-08

The first release on GitHub.

### Added
- **English**: the whole app, issues, advice, notifications and Home Assistant sensor names in English or Dutch. Switch with NL | EN in the top bar; the first start follows your browser language.
- **DNS leaks**: devices that bypass your own DNS server (Pi-hole, AdGuard) with plain DNS, DNS-over-TLS or DNS-over-HTTPS.
- **Firewall audit**: rules that never match, and allow rules that open your main network to IoT, guests or the internet.
- **Ubiquiti security advisories** matched against the firmware of your devices and Network app (checked every 6 hours, can be switched off).
- **Internet outages and availability** over 24 hours, 7, 30 and 90 days and per month.
- **Usage per device**, per day, and per category when Traffic Identification is on.
- **Failed Wi-Fi connections** per band, with the step where it went wrong, plus the anomalies UniFi itself noticed per device.
- **Neighbouring networks and channel advice** per access point, using interference Sonar measured before (also from non-Wi-Fi sources).
- **Fixed pause times** for groups of devices, also across midnight.
- **Wi-Fi speed at this spot**: a speed test from your phone or laptop to Sonar, with room, AP, band and signal.
- **Public IP changed** on the timeline and as a notification.
- **Network segmentation**: networks, firewall zones, an interactive "access between networks" diagram, and smart-home devices on the main network.
- **Change log** of settings, a **network map**, **pausing the internet** per device and **Home Assistant via MQTT** with auto-discovery.
- **3D globe** on the world page, with flowing streams per connection.

### Changed
- Firewall rule targets show the hostname or IP address instead of the vendor name.

## 1.2.0 – 2026-11-05

### Added
- `update` command inside the Proxmox container, like the community scripts.
- World map with live connections per country, zooming, and details of blocked traffic.
- "This device" on the overview, and data usage per day and month.
- Notifications for new devices and rotating private Wi-Fi addresses.

## 1.1.0 – 2026-11-05

### Added
- Sending notifications (Home Assistant, ntfy, Discord, Slack, webhook).
- Wi-Fi settings checks, ports open to the internet, and patterns per device and access point.
- Internet page with live traffic and a speed test on the gateway.

## 1.0.0 – 2026-11-05

- First version: overview, issues with explanation and advice, devices, clients, IPS, timeline and the setup wizard.
