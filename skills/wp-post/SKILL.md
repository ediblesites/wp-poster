---
name: wp-post
description: >
  Publish and update WordPress posts using the wp-post CLI tool.
  Use when the user wants to: create a new WordPress post from a markdown or HTML file,
  update an existing WordPress post, publish content to WordPress, draft a blog post
  for WordPress, or work with files that have wp-post YAML frontmatter.
  Also use when the user asks to "post this", "publish this", or "send to WordPress".
  Handles frontmatter authoring, format selection, automatic id writeback,
  and wp-post invocation.
allowed-tools:
  - Bash
  - Read
  - Edit
  - Write
  - Glob
  - Grep
---

# wp-post

Post files with YAML frontmatter to WordPress via REST API.

## Workflow

### 1. Determine create vs update

- If the file already has `id:` in frontmatter → this is an **update**. Proceed to step 3.
- If no `id:` → this is a **new post**. `id` and `slug` are written back automatically after creation (step 7).

### 2. Author the file

Write content with YAML frontmatter between `---` delimiters. `title` is required; all other fields are optional. For the complete field reference, see [references/frontmatter.md](references/frontmatter.md).

Minimal example:

```markdown
---
title: My New Post
categories: [News]
---
Content goes here.
```

### 3. Choose format and invoke

```bash
# Markdown content → Gutenberg blocks
wp-post file.md --markdown

# HTML or raw content → posted as-is
wp-post file.html --raw

# Preview without posting
wp-post file.md --test --markdown

# Post as draft regardless of frontmatter status
wp-post file.md --markdown --draft
```

Each heading gets an `id` from its text, so `[jump](#the-browser-fallback)` reaches `## The Browser Fallback`. A site that sets its own ids has `"heading_ids": false` in its `.wp-poster.json`; there, write fragment links for the ids the site makes.

Format resolution (first match wins): CLI flags → frontmatter `format:` → config `default_format`. There is no default: when none of these sets it (or a value is not `raw` or `markdown`), wp-post stops with an error and posts nothing, and `--test` stops the same way. Set `format:` in every file you author, or `default_format` in the site's config. The config is found from the current directory, so run wp-post from inside the project.

Use `--test` before the real post when generating new content or converting markdown, to verify the output looks correct.

### 4. Images

All images are uploaded to the WordPress media library automatically.

- **Featured image**: set `featured_image:` in frontmatter to a local path or URL.
- **Inline images** (markdown mode only): `![alt](file.jpg)` and `![alt](url)` are uploaded and their URLs are rewritten to the WordPress copy. `![alt](url "caption")` adds a `<figcaption>`. HTML `<figure>`/`<img>` tags are also handled. An image alone in its paragraph (linked or not) becomes a `wp:image` block; an image among text stays an inline `<img>`.
- Remote upload failure → original URL kept. Local file missing → image dropped.
- `--test` makes no network calls: nothing is uploaded or downloaded, and each image keeps its `src` as written.

A link wrapping an image, a title, an optional description and an optional publisher line becomes a `wp:mamaduka/bookmark-card` block, always horizontal, and its images are not uploaded. Blank lines between the parts are fine:

```markdown
[![](https://site.com/image.jpg)

Article title

One-line summary.

![](https://site.com/favicon.ico)www.site.com](https://site.com/article)
```

The last line is the publisher only when it is a host name (optionally after a favicon image); otherwise the publisher is the link's host. A plain `[Title](url)` stays a link. For a card to a post on the same site, use `[!BOOKMARK]`.

Images are deduplicated per-article against the media library: before uploading, the script looks up an existing attachment under the article's scoped filename and reuses it only if it holds the same bytes. An image changed in place (same file name, new bytes) is uploaded again under a name with a hash of its bytes (`<scope>-hero-1a2b3c4d.webp`), so republishing is enough to replace it; the old upload is kept. Inline image URLs that already point at the target site are reused directly (the existing attachment is resolved by exact `source_url`, with no re-download or re-upload).

### 5. Embedded Gutenberg blocks (markdown mode)

Raw Gutenberg block markup can be embedded directly in markdown, the same way
HTML can be embedded in markdown. It passes through to WordPress verbatim:

```markdown
Regular markdown paragraph.

<!-- wp:cover {"url":"https://example.com/bg.jpg"} -->
<div class="wp-block-cover"><p>Cover content</p></div>
<!-- /wp:cover -->

More markdown.
```

- The opening `<!-- wp:... -->` comment must start at the beginning of a line.
- Nested blocks (`wp:columns`/`wp:column`, `wp:group`) and self-closing blocks
  (`<!-- wp:archives /-->`) are supported.
- Content inside the block is not processed: no markdown conversion, no image
  upload/rewrite. URLs in embedded blocks are the author's responsibility.
- An unclosed block is a fatal error (reported with its line number); the post
  is not created.
- Gutenberg markup inside fenced code blocks is left as code, not extracted.

### 6. Callouts (markdown mode)

Eight callout types are written as GFM blockquotes and render as core
Gutenberg blocks coloured from the theme's palette:

```markdown
> [!NOTE]
> Supporting detail worth setting apart.

> [!SUMMARY]
> - First key point
> - Second key point

> [!FAQ]
> **How long does setup take?**
> About ten minutes.
>
> **Is there a free tier?**
> Yes, up to 100 posts.

> [!BOOKMARK]
> /my-other-post/
```

| Type                                             | Renders as                                                                                          |
|---------------------------------------------------|-------------------------------------------------------------------------------------------------------|
| `NOTE`, `TIP`, `IMPORTANT`, `WARNING`, `CAUTION` | A `wp:group` with a coloured left border, icon, and label                                           |
| `SUMMARY`                                        | The same group; write a markdown list for key points                                                |
| `FAQ`                                            | One `wp:details` accordion per `**question**` line                                                  |
| `BOOKMARK`                                       | A card resolved from the target post (`wp:media-text` with a featured image, else a bordered group) |

Type names are case-insensitive. A blockquote that does not start with a
recognised `[!TYPE]` marker stays an ordinary `wp:quote`.

`[!FAQ]` starts a new question on a line that is **entirely** bold text
(`**...**`) and that is either the body's first line or preceded by a
blank line. Both halves of that rule bite, in opposite directions:

```markdown
> [!FAQ]
> **How long does setup take?**      <- first line: a question
> About ten minutes.
>
> **Is there a free tier?**          <- blank line above: a question
> Yes.
> **Terms apply.**                   <- no blank line above: stays in the answer
```

So leave a blank line before every question, or the FAQ merges into one
answer - and *do not* leave one before a bold lead-in inside an answer, or
it becomes a spurious accordion with the wrong title.

A lead-in with any text after the bold is never mistaken for a question,
because the bold must be the whole line. That is the form to use:

```markdown
>
> **Note:** this stays part of the answer.
```

See issue #20.

`[!BOOKMARK]` accepts a slug, a `/path/`, or a full URL, and looks the
target up through the REST API to build the card. Under `--test`, or when
the target cannot be found, it degrades to a plain link card.

Backgrounds always come from the theme palette (`tertiary` by default), so
callouts pick up the site's own tint. The accent - the left border, the
icon, and the label - depends on the type:

| Types                                            | Accent                       |
|--------------------------------------------------|------------------------------|
| `NOTE`, `TIP`, `IMPORTANT`, `WARNING`, `CAUTION` | GitHub's conventional hues   |
| `SUMMARY`, `FAQ`, `BOOKMARK`                     | theme `primary-alt-accent`   |

The five GFM admonitions carry hues because readers already associate them
with meanings - amber warns, red stops. A theme palette cannot express
that, since its slots are named by role (`primary`, `secondary`) rather
than by hue, so every type would look identical and only the icon would
tell them apart. The three types with no cross-site convention stay on a
theme slug so a site's own brand still shows through, in a tone that
separates them from the hue-coded five without competing with them.

Defaults: note `#0969da`, tip `#1a7f37`, important `#8250df`, warning
`#9a6700`, caution `#d1242f`.

Override per project in `.wp-poster.json`:

```json
"callouts": {
  "background": "tertiary",
  "padding": "1.25rem",
  "types": {
    "caution": {"color": "primary"}
  }
}
```

- `color` - a hex literal like `#cf2e2e`, or a palette slug like `primary`
  to tie a type to the site's brand instead of the convention.
- `icon` - inline HTML replacing the built-in SVG. Set `""` to remove it.

### Callout labels and language

Labels are not configurable. They come from a table shipped with
wp-poster, selected by the destination site's `locale` in the
`network.sites` map:

| lang | note | tip | important | warning | caution | summary | faq | bookmark |
|------|------|-----|-----------|---------|---------|---------|-----|----------|
| en | Note | Tip | Important | Warning | Caution | In short | Frequently asked questions | Read next |
| de | Hinweis | Tipp | Wichtig | Warnung | Vorsicht | Kurz gesagt | Häufige Fragen | Weiterlesen |
| es | Nota | Consejo | Importante | Advertencia | Precaución | En resumen | Preguntas frecuentes | Sigue leyendo |
| fr | Note | Astuce | Important | Avertissement | Attention | En bref | Questions fréquentes | À lire ensuite |
| it | Nota | Suggerimento | Importante | Avvertenza | Attenzione | In breve | Domande frequenti | Leggi anche |
| ja | 注記 | ヒント | 重要 | 警告 | 注意 | 要点 | よくある質問 | あわせて読みたい |
| ko | 참고 | 팁 | 중요 | 경고 | 주의 | 요약 | 자주 묻는 질문 | 이어서 읽기 |
| zh | 备注 | 提示 | 重要 | 警告 | 注意 | 摘要 | 常见问题 | 延伸阅读 |
| zh_tw | 備註 | 提示 | 重要 | 警告 | 注意 | 摘要 | 常見問題 | 延伸閱讀 |
| th | หมายเหตุ | เคล็ดลับ | สำคัญ | คำเตือน | ข้อควรระวัง | สรุป | คำถามที่พบบ่อย | อ่านต่อ |
| ar | ملاحظة | نصيحة | مهم | تحذير | تنبيه | باختصار | الأسئلة الشائعة | اقرأ أيضًا |
| he | הערה | טיפ | חשוב | אזהרה | זהירות | בקצרה | שאלות נפוצות | להמשך קריאה |

A locale like `de_DE` takes its language prefix; `zh_TW` matches its own
`zh_tw` row first. A language with no entry
falls back to English and warns. A project with no `network.sites` map has
no locale and takes English silently.

`--test` resolves the locale the same way, so a preview shows the labels a
publish would emit.

Arabic and Hebrew are right-to-left; the labels are correct but the icon
gap and the accent bar still anchor to the left. Bidi is not yet handled.

Icons are inline `<svg>`, which WordPress strips from post content unless
the publishing user has the `unfiltered_html` capability. wp-post detects
this after publishing and warns; grant the capability, or set `icon` to
`""` or an emoji.

### 7. Automatic id/slug writeback (new posts only)

When `wp-post` creates a new post (no `id:` in frontmatter), it automatically writes the returned `id` and resolved `slug` back into the file's frontmatter. This prevents duplicate posts on re-run.

No manual action is required. After a successful create, the file is updated in-place and `wp-post` prints `✓ Wrote id and slug back to <file>`.

If WordPress resolved a slug conflict (e.g. `my-post` → `my-post-2`), the `slug` field is updated to match.

### 8. Translation linking (MSLS multisite)

For WordPress multisite networks with MSLS, wp-post can automatically link
translation siblings.

Add `translation_set` to frontmatter to group posts across sites:

```yaml
---
title: About Us
translation_set: about-us
---
```

On every publish, wp-post checks if siblings with the same `translation_set`
exist on other sites (and have been published with an `id`). If so, it writes
the MSLS options to link all members and reads each one back to confirm it
persisted.

- `translation_set` is opt-in. Posts without it are standalone.
- Linking runs on every publish (create and update) and is idempotent, so a
  failed or drifted link write self-heals on the next publish - no manual fix.
- Each write is retried on transient failure; if a member still can't be linked
  the failure is reported (`msls_failures` in the JSON output) and `wp-post`
  exits non-zero, so automation notices instead of silently losing links.
- The first post in a set has nothing to link — linking occurs when the
  second (or later) sibling is published.

Set up a multisite project with `wp-post --init-network`. This writes a single
root `.wp-poster.json` holding shared credentials plus a `network.sites` map,
where each site entry carries `content_path`, `site_url`, `locale`, and
`blog_id`. No per-site config files are needed (older per-site
`.wp-poster.json` files are still honored as a fallback).

### 9. Clearing the cache

After publishing, the SpinupWP plugin purges the nginx page cache on its own.
Nothing purges Cloudflare's edge on a save: on a zone that caches HTML at the
edge (nanopo.st keeps a 4-hour edge copy), the plain URL shows the old page
until `wp-post --purge --file` runs or the copy expires. `--purge` clears nginx,
then Cloudflare. Use it when a change bypassed the plugin, or to clear the edge:

    wp-post --purge --file content/de/my-post/index.md   # one page
    wp-post --purge --site de                            # one site
    wp-post --purge --network                            # every site

Most importantly, run `--purge --site` or `--purge --network` after publishing
a post with `translation_set`. MSLS links are written in a way that does not
trigger WordPress's own cache invalidation, so sibling-language pages keep
serving a stale language switcher until purged.

Requires `wp_cli_alias` in `.wp-poster.json`. The Cloudflare step reads its
token from `CLOUDFLARE_PURGE_TOKEN` or `~/.config/cloudflare/purge-token`; with
neither, it is skipped with a note. Never print the token.

## Configuration

wp-post finds credentials from (first match wins):

1. CLI flags: `--site-url`, `--username`, `--app-password`
2. Environment variables: `WP_SITE_URL`, `WP_USERNAME`, `WP_APP_PASSWORD`
3. Config file `.wp-poster.json` (walks up from cwd, then `~/.wp-poster.json`, then `~/.config/wp-poster/config.json`)

Check active config: `wp-post --config-path`

If no credentials are configured, run `wp-post --init` for interactive setup.

- `wp_cli_alias` - required for `--purge`; network projects also use it for
  MSLS translation linking (step 8). A value starting with `@` is a WP-CLI
  alias; anything else is used as a `wp --ssh=` target, but only `--purge`
  understands that form - MSLS translation linking requires the `@alias` form.
  Network projects read `network.wp_cli_alias` instead.

## Error handling

- If `wp-post` exits non-zero or returns `{"success": false, ...}`, report the error to the user. Do not retry automatically.
- If the user's file is missing `title:` in frontmatter, add it before invoking.
- If credentials are missing, suggest `wp-post --init` or the three config methods above.
