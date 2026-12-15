# Vendored frontend dependencies

Pinned copies of third-party browser libraries, served from this app rather
than a CDN. A CDN outage would break charts and Markdown rendering, a floating
version tag would ship unreviewed upgrades silently, and a CDN compromise would
mean arbitrary script execution on the dashboard.

| File | Library | Version | Source |
|---|---|---|---|
| `chart.umd.min.js` | Chart.js | 4.6.3 | `https://cdn.jsdelivr.net/npm/chart.js@4.6.3/dist/chart.umd.min.js` |
| `htmx.min.js` | htmx | 4.0.2 | `https://cdn.jsdelivr.net/npm/htmx.org@4.0.2/dist/htmx.min.js` |
| `marked.min.js` | marked | 18.4.2 | `https://cdn.jsdelivr.net/npm/marked@18.4.2/lib/marked.umd.js` |
| `purify.min.js` | DOMPurify | 3.5.1 | `https://cdn.jsdelivr.net/npm/dompurify@3.5.1/dist/purify.min.js` |

To upgrade, download the new pinned URL over the existing file and update the
version in this table.
