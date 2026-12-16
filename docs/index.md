---
# https://vitepress.dev/reference/default-theme-home-page
layout: home
head:
  - [link, { rel: canonical, href: "https://redisroaring.com/" }]
  - [meta, { name: author, content: "Antonio Viggiano" }]
  - [meta, { property: "og:type", content: website }]
  - [meta, { property: "og:site_name", content: "Redis Roaring" }]
  - [meta, { property: "og:title", content: "Redis Roaring – Compressed bitmaps in Redis 8.12" }]
  - [meta, { property: "og:description", content: "Documentation for the redis-roaring module and a guide to migrating to native Roaring bitmaps in Redis." }]
  - [meta, { property: "og:url", content: "https://redisroaring.com/" }]
  - [meta, { property: "og:image", content: "https://redisroaring.com/og-image.png" }]
  - [meta, { property: "og:image:type", content: "image/png" }]
  - [meta, { property: "og:image:width", content: "1200" }]
  - [meta, { property: "og:image:height", content: "630" }]
  - [meta, { property: "og:image:alt", content: "Redis Roaring and its bitmap logo" }]
  - [meta, { name: "twitter:card", content: summary_large_image }]

hero:
  name: "Redis Roaring"
  text: "Roaring bitmaps in Redis 8.12"
  tagline: "redis-roaring is in maintenance mode. Use native Redis bitmaps for new deployments."
  image:
    src: /logo.svg
    alt: Redis Roaring logo
  actions:
    - theme: brand
      text: Use native Redis bitmaps
      link: https://redis.io/docs/latest/develop/data-types/strings/bitmaps/#roaring-compressed-bitmaps
    - theme: alt
      text: Migrate from redis-roaring
      link: /guide/migrate-to-redis
features:
  - title: Module installation
    details: Build the standalone module or run its Docker image for an existing deployment.
    link: /guide/getting-started

  - title: Module commands
    details: Look up syntax and examples for the module’s R.* and R64.* commands.
    link: /commands/

  - title: How Roaring bitmaps work
    details: Learn how Roaring bitmaps store sets of integers.
    link: /guide/what-is-roaring-bitmap
---

The [official Redis 8.12 blog post](https://redis.io/blog/more-room-for-your-data-and-simpler-application-workflows-in-redis-812/) explains how `redis-roaring` brought compressed bitmaps to Redis core.
Maintenance of the standalone module focuses on critical fixes and migration support. [Redis 8.12.0 release notes](https://github.com/redis/redis/releases/tag/8.12.0)

## Contributors

<TheContributors />
