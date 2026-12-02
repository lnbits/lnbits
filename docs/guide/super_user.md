---
layout: default
title: Super user
nav_order: 1
---

<a href="https://lnbits.com" target="_blank" rel="noopener noreferrer">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://i.imgur.com/QE6SIrs.png">
    <img src="https://i.imgur.com/fyKPgVT.png" alt="LNbits" style="width:300px">
  </picture>
</a>

![phase: stable](https://img.shields.io/badge/phase-stable-2EA043)
![PRs: welcome](https://img.shields.io/badge/PRs-Welcome-yellow)
[<img src="https://img.shields.io/badge/community_chat-Telegram-24A1DE">](https://t.me/lnbits)

# LNbits Super User (SU)

**Table of Contents**

- [What is the Super User?](#what-is-the-super-user)
- [When is the Super User created?](#when-is-the-super-user-created)
- [Disabeling the Admin UI](#disabeling-the-admin-ui)
- [Super User identity and storage](#super-user-identity-and-storage)
- [Security model since v1](#security-model-since-v1)
- [Admin vs Super User](#admin-vs-super-user)
- [Operational guidance](#operational-guidance)
- [Additional guides](#additional-guides)

<details>
  <summary><strong>TLDR</strong></summary>

- **No Admin UI → No Super User.** The Super User (SU) exists only when `LNBITS_ADMIN_UI=true`.
- Certain built-in actions require the SU, including **changing the funding source**, **restarting the server from the UI**, and **crediting or debiting accounts**.
- **Login changes since v1:** Logging in by **user ID** for SU and admins is **disabled**. On first visit after enabling the Admin UI you will be prompted to set a **username and password** for the SU.
- Admins are trusted server operators. They can install Python extensions that run with the permissions of the LNbits server process and read spending keys for any wallet, including the SU's.

</details>

## What is the Super User?

The **Super User** is the owner-operator account of an LNbits instance. Think of it as your “break glass” operator with a few capabilities that are intentionally reserved for the person ultimately responsible for the server and the funding rails.

The SU is created alongside the [Admin UI](./admin_ui.md) and is meant to keep environment operations pleasant in the UI while keeping the most sensitive knobs in trusted hands.

**Key SU capabilities**

- **Change the funding source** for the instance
- **Restart the LNbits server** from the web UI
- **Credit or debit accounts** for operational corrections

## Admin vs Super User

This table covers direct access through the built-in UI and API. Python extensions installed by an Admin have the same access to files and data as LNbits itself.

| Capability               | Admin      | Super User |
| ------------------------ | ---------- | ---------- |
| View Admin UI            | If enabled | If enabled |
| Change funding source    | —          | ✓          |
| Credit or debit accounts | —          | ✓          |
| Restart server from UI   | —          | ✓          |
| Manage users and wallets | ✓          | ✓          |
| Instance-level settings  | ✓          | ✓          |
| Manage notifications     | ✓          | ✓          |
| Exchange rates           | ✓          | ✓          |
| View all Payments        | ✓          | ✓          |

## When is the Super User created?

- The SU is created **only** when you enable the Admin UI: `LNBITS_ADMIN_UI=true`.
- If the Admin UI is **disabled**, there is **no SU** and all SU-only UI is hidden.

## Disabeling the Admin UI

> [!IMPORTANT]
> Read the [Admin UI guide](./admin_ui.md) before Disabeling. You are turning on a management surface; do it deliberately.

Set the environment variable in your deployment:

```bash
# .env
LNBITS_ADMIN_UI=false
```

## Super User identity and storage

LNbits stores the **Super User ID** at:

```
/lnbits/data/.super_user
```

- Back this up along with the rest of `/lnbits/data` as part of your secure backup routine.
- Changing who is the SU is a host CLI operation. The Admin UI protects the SU account from demotion and deactivation.

## Security model since v1

- **User-ID logins are disabled** for SU and admin roles.
- **Credentialed login is required:** set a **username and password** for the SU at first run of the Admin UI.

## Operational guidance

These are practical tips for running a safe and friendly instance.

- Grant **Admin** only to someone you trust to run code on the server and spend from its wallets.
- Keep the **SU** reserved for the person legally or operationally responsible for the **funding source**.
- Use admin roles for regular day-to-day management and keep the SU for reserved SU tasks only.

## Additional guides

- **[Admin UI](./admin_ui.md)** — Manage server settings in the browser instead of editing `.env` or using the CLI for routine tasks.
- **[User Roles](./user_roles.md)** — Overview of roles and what they can do.
- **[Funding sources](./funding-sources-table.md)** — Available options and how to enable and configure them.
- **[Install LNbits](./installation.md)** — Choose your preferred way to install LNbits.

## Powered by LNbits

LNbits empowers everyone with modular, open source tools for building Bitcoin-based systems — fast, free, and extendable.

If you like this project, [send some tip love](https://demo.lnbits.com/tipjar/DwaUiE4kBX6mUW6pj3X5Kg) or visit our [Shop](https://shop.lnbits.de)

[![LNbits Shop](https://demo.lnbits.com/static/images/bitcoin-shop-banner.png)](https://shop.lnbits.com/)
[![Visit LNbits Shop](https://img.shields.io/badge/Visit-LNbits%20Shop-7C3AED?logo=shopping-cart&logoColor=white&labelColor=5B21B6)](https://shop.lnbits.com/)
[![Try myLNbits SaaS](https://img.shields.io/badge/Try-myLNbits%20SaaS-2563EB?logo=lightning&logoColor=white&labelColor=1E40AF)](https://my.lnbits.com/login)
[![Read LNbits News](https://img.shields.io/badge/Read-LNbits%20News-F97316?logo=rss&logoColor=white&labelColor=C2410C)](https://news.lnbits.com/)
[![Explore LNbits Extensions](https://img.shields.io/badge/Explore-LNbits%20Extensions-10B981?logo=puzzle-piece&logoColor=white&labelColor=065F46)](https://extensions.lnbits.com/)
