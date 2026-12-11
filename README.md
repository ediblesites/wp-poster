# WordPress Poster

Post files with frontmatter to WordPress via REST API.

## Installation

```bash
git clone https://github.com/ediblesites/wp-poster
cd wp-poster
./install.sh
```

## Usage

```bash
# First-time setup (creates .wp-poster.json, tests connection)
wp-post --init

# Post a file (content posted without Gutenberg conversion)
wp-post my-file.html

# Post as draft (overrides frontmatter status)
wp-post my-file.html --draft

# Convert markdown to Gutenberg blocks
wp-post my-file.md --markdown

# Force raw posting (override format frontmatter)
wp-post my-file.md --raw

# Test mode - preview without posting
wp-post my-file.html --test

# Verbose mode - debug output
wp-post my-file.html --verbose

# Show active config file path
wp-post --config-path

# Clear the SpinupWP page cache
wp-post --purge --file my-file.md      # just that page
wp-post --purge --site de              # one site in a network
wp-post --purge --network              # every site in the network
```

## Configuration

Three ways to configure:
1. **Interactive**: `wp-post --init` (creates `.wp-poster.json` in current directory)
2. **Environment variables**: `WP_SITE_URL`, `WP_USERNAME`, `WP_APP_PASSWORD`
3. **Command line**: `--site-url`, `--username`, `--app-password`

### Config File Discovery

Config files are searched in this order (first match wins):
1. **Local/project**: Walks up from current directory to find nearest `.wp-poster.json`
2. **User global**: `~/.wp-poster.json`
3. **XDG config**: `~/.config/wp-poster/config.json`
4. **App default**: Script directory `.wp-poster.json`

This means project-specific configs override global configs, and running from `/project/src/deep/` will find `/project/.wp-poster.json`.

### Config File Format

```json
{
  "site_url": "https://example.com",
  "username": "your-username",
  "app_password": "your-app-password",
  "author_context": "default-author",
  "default_format": "raw",
  "wp_cli_alias": "myhost/sites/example.com/files",
  "ssh": {
    "key": "~/.ssh/my_key",
    "user": "ssh-user",
    "host": "192.168.1.1",
    "wp_path": "~/public_html"
  }
}
```

The `ssh` section is optional metadata for external tooling (not used by wp-post directly).

`wp_cli_alias` is required for `--purge`, and network projects also use it for
MSLS translation linking. A value starting with `@` is a WP-CLI alias resolved
through `~/.wp-cli/config.yml`; anything else is used as a `wp --ssh=` target,
which needs no WP-CLI config at all - but only `--purge` understands that
form. MSLS translation linking passes the alias straight to `wp` and requires
the `@alias` form; an ssh target there will break translation linking even
though `--purge` keeps working. Network projects read `wp_cli_alias` from
`network.wp_cli_alias` instead, where it already exists.

For `--purge --file`, config is resolved by walking up from the target file,
not from the working directory, so purging a file in another project always
uses that project's configuration.

### Credential Validation
Running `wp-post my-file.md` without credentials will show helpful error messages:
- Lists exactly which credentials are missing
- Suggests `wp-post --init` for interactive setup
- Shows all configuration options with examples

## Frontmatter

```yaml
---
id: 123                            # update existing post (omit to create new)
title: Post Title
slug: post-slug
status: draft|publish              # --draft flag overrides this
format: raw|markdown               # --markdown/--raw flags override this
excerpt: Post excerpt
author: username|user_id           # overrides config author_context
post_type: post|page|custom-post-type
template: template-name            # page template (for pages)
parent: 123                        # parent post ID (for hierarchical types)
menu_order: 3                      # order (types with page-attributes); others warn
featured_image: path/to/image.jpg  # relative to cwd, or https://...
categories: [Cat1, Cat2]           # posts only, auto-created if missing
tags: [tag1, tag2]                 # posts only, auto-created if missing
taxonomies:
  custom_taxonomy: Term Name       # any taxonomy, auto-created if missing
meta:                              # keys need show_in_rest; dropped keys warn
  custom_field: value
acf:
  field_name: value
rankmath:
  title: SEO Title                 # shorthand keys: title, description, focus_keyword
  description: SEO desc            # full rank_math_* keys also accepted
  focus_keyword: keyword
date: 2025-01-01T10:00:00
---
```

Config file supports `author_context` for default author (set via `--init`).

Use `--verbose` or `-v` for detailed debug output.

## Format

The format is required: `markdown` converts the file to Gutenberg blocks, `raw` posts it as-is. There is no default. When no flag, frontmatter `format` or config `default_format` sets it, wp-post stops before posting (and `--test` stops too) with an error naming the file and the config file it read, because a markdown file posted raw goes live as literal `## Heading` and `**bold**`. A value other than `raw` or `markdown` (say `md`) is an error as well. A site that wants a default sets `default_format` in its `.wp-poster.json`.

The config is found from the directory you run wp-post in, not from the file's location (see Config File Locations), so run it from inside the project for its `default_format` to apply.

### Precedence

Command line flags override frontmatter, which overrides the config file's default:

| Source | Example | Notes |
|--------|---------|-------|
| Config | `"default_format": "markdown"` | set in `.wp-poster.json` |
| Frontmatter | `format: markdown` | per-file setting |
| CLI | `--markdown` / `--raw` | overrides all above |
| None of these | - | error, nothing is posted |

```bash
# File has format: markdown, but post raw anyway
wp-post my-file.md --raw

# File has no format, convert to Gutenberg
wp-post my-file.md --markdown

# Let frontmatter decide
wp-post my-file.md
```

### Supported Markdown

- **Headings**: `# ## ###`. Each heading gets an `id` slugged from its text, GitHub style, so `[jump](#the-browser-fallback)` reaches `## The Browser Fallback`. Markup and punctuation are dropped, and a repeated heading gets `-1`, `-2` within the post. A site that sets its own ids, for example from `sanitize_title()` in a plugin, sets `"heading_ids": false` in its `.wp-poster.json`, so wp-post does not replace them. `--test` follows the setting too.
- **Text**: **bold**, *italic*, ~~strikethrough~~. Bold and italic with `*` work next to punctuation, as in `**Rates:**Before.` or `**簡潔な回答：**確認します`, although CommonMark leaves those literal. A `*` pair that still reaches the page as literal asterisks prints a warning with its line number.
- **Lists**: ordered (1. 2. 3.) and unordered (- * +) with nesting
- **Links**: `[text](url)`
- **Images**: `![alt](path)` and `![alt](url "caption")` — see [Images](#images) below
- **Blockquotes**: `>` including multi-line
- **Code blocks**: ``` with syntax highlighting
- **Tables**: `| header | header |`
- **Horizontal rules**: `---`, `***`, `___`
- **Inline code**: `` `code` ``
- **Shortcodes**: `[gallery]` - passed through to WordPress
- **Embedded Gutenberg blocks**: raw `<!-- wp:... -->` markup - passed through verbatim, see below

### Embedded Gutenberg blocks

Raw Gutenberg block markup can be embedded in markdown, the same way HTML can be embedded in markdown:

```markdown
Regular markdown paragraph.

<!-- wp:cover {"url":"https://example.com/bg.jpg"} -->
<div class="wp-block-cover"><p>Cover content</p></div>
<!-- /wp:cover -->

More markdown.
```

Rules:

- The opening `<!-- wp:... -->` comment must start at the beginning of a line.
- Nested container blocks (`wp:columns`/`wp:column`, `wp:group`) and self-closing blocks (`<!-- wp:archives /-->`) are supported.
- Content inside an embedded block is not processed: no markdown conversion, no escaping, and no image upload/rewrite. URLs inside embedded blocks are the author's responsibility.
- An unclosed block is a fatal error reported with its file line number; the post is not created.
- Gutenberg markup inside fenced code blocks is shown as code, not extracted.

## Images

All images are uploaded to the WordPress media library — both the `featured_image` frontmatter field and inline images in markdown mode.

### Featured image

Set `featured_image` in frontmatter to a local file path (relative to cwd) or a remote URL. The file is uploaded and set as the post thumbnail.

### Inline images (markdown mode only)

Inline images in the post body are uploaded and their URLs are rewritten to point to the WordPress media copy. Supported syntaxes:

| Syntax                            | Behavior                                          |
|-----------------------------------|---------------------------------------------------|
| `![alt](local.jpg)`              | Local file uploaded to media library               |
| `![alt](https://example.com/img)`| Remote URL downloaded and re-uploaded (unless already on this site - see below) |
| `![alt](url "caption text")`     | Caption becomes a `<figcaption>` on the image block|
| `<figure><img src="..."></figure>`| HTML image tags also detected and uploaded         |
| `<img src="...">`                | Standalone img tags handled the same way           |

**Failure behavior:**
- Remote URL upload fails → original URL is kept as-is
- Local file missing or upload fails → image is dropped from output

An image alone in its paragraph becomes a Gutenberg `wp:image` block (center-aligned, full size). When a caption is present, it appears as a `<figcaption>`. A linked image alone in its paragraph, `[![alt](img)](https://example.com/)`, becomes one `wp:image` block with that link (`linkDestination: custom`). An image among text, in a heading, a list item or a table cell stays a plain inline `<img>`, because a block cannot sit inside a paragraph.

### Bookmark cards (external links)

A link that wraps an image, a title, an optional description and an optional publisher line becomes a `wp:mamaduka/bookmark-card` block (needs the Mamaduka Bookmark Card plugin on the site). Blank lines between the parts are allowed:

```markdown
[![](https://site.com/image.jpg)

Article title

One-line summary of the article.

![](https://site.com/favicon.ico)www.site.com](https://site.com/article)
```

- The first line after the image is the title. The last line is the publisher when it is a host name (`www.site.com`), with an optional favicon image before it. Every line between them is the description.
- No publisher line → the publisher is the link's host, without `www.`. Only a title → the description is empty.
- The card is always in the plugin's horizontal style (`is-style-horizontal`).
- The card's images are not uploaded: the block keeps the original URLs, as the editor does. Image alt text is dropped.
- A link without the leading image, `[Title](url)`, stays an ordinary link. For a card to another post on the same site, use the `[!BOOKMARK]` callout instead.

### Media library dedup

Each article publishes its media into a per-article namespace in the WordPress media library. Before uploading, the script queries for an existing attachment under that namespace; if a match is found it is reused, so republishing a post does **not** create duplicate media or trigger WordPress's `image-1.jpg`, `image-2.jpg` filename suffixing.

**How the namespace is derived:** the markdown file's parent directory basename, sanitized to slug form. For `content/old-tablet-bedtime-routine-display/index.md` the scope is `old-tablet-bedtime-routine-display`. For markdown files at the project root with no meaningful parent directory, the markdown filename stem is used as a fallback. The scope becomes a prefix on every image uploaded for that article: `hero.webp` from that article uploads as `old-tablet-bedtime-routine-display-hero.webp`. Inline images are scoped the same way as the featured image.

The lookup uses `GET /wp/v2/media?search=<scope>-<stem>` (WordPress matches the attached file's name, not only the title) and keeps only a candidate whose file is exactly the scoped filename, so a `foo.jpg` upload will not be confused with an existing `foo.png`. It does not look up by slug: WordPress keeps underscores, adds `-2` when a slug is taken, and an edited title changes it, so a slug built from the filename often misses. Cross-article filename collisions are impossible because the scope is part of the filename.

**Changed images:** a new upload's name also carries a short hash of its bytes: `hero.webp` uploads as `old-tablet-bedtime-routine-display-hero-1a2b3c4d.webp`. An attachment under the name for the current bytes is reused as it is. When the image is regenerated in place (same file name, new bytes), the hash changes, so the next publish uploads the new version and the post points at it - no manual delete is needed, and the new URL means no cache serves the old picture. An attachment uploaded under the plain scoped name (before names carried a hash) is reused only if it holds the same bytes: a different `filesize` settles it, otherwise its file (the original, for a scaled upload) is downloaded and compared. A URL source is downloaded on each publish so its bytes can be compared too. The earlier upload is never deleted, because on a multisite with a shared media library a translation in a same-named directory has the same scope and may still use it; the publish prints its id so you can remove it by hand if nothing uses it.

**Images already hosted on this site:** when an image URL's host matches the target site, the image is never downloaded or uploaded. The script searches the media library for the file name and takes the attachment that holds the file at that exact upload path - as its own file, a resized copy (`-1024x768`), or the original of a scaled image. The host and any subsite prefix (`/fr/wp-content/...`) are ignored in the match, so this works on a multisite with a shared media library. The body keeps the URL as written; a match only adds the attachment id. A same-basename image at a different upload path is not aliased. If no attachment matches, a body image keeps its URL with no id; a featured image (which needs an id) falls back to a scoped upload, which the scoped lookup finds again on the next publish.

**Caveats:**
- Each *local* image gets its own per-article copy, even if two articles intentionally reference the same source file (e.g. a site logo). For intentional cross-article sharing, reference the WordPress media URL directly in your markdown - same-host URLs reuse the existing attachment (see above) rather than re-uploading.
- Renaming an article's parent directory changes the scope, so the next publish uploads a fresh scoped attachment - the prior one becomes orphaned in the media library.
- Sources whose URL has no usable filename (e.g. `https://picsum.photos/400/300`) cannot be scoped or deduped and will upload fresh on each run.
- Each real change to an image leaves its earlier upload in the media library (see Changed images above).
- Calling `upload_media` directly without going through `post_to_wordpress` (no article context) intentionally skips the dedup query entirely - filename-only dedup is unsafe across articles.

`--test` makes no network calls. Nothing is uploaded or downloaded, and each image keeps its `src` exactly as the source wrote it.

## Test Mode

Preview content without posting:

```bash
wp-post my-file.html --test
wp-post my-file.md --test --markdown
```

## Cache purging

`--purge` clears the SpinupWP page cache, then Cloudflare's edge cache. It
requires exactly one scope:

| Scope                 | Clears                                            |
|-----------------------|---------------------------------------------------|
| `--file <path>`       | the single page published from that file          |
| `--site [key]`        | one site (network key, or bare for a single site) |
| `--network`           | every site in the network                         |

`--file`, `--site`, and `--network` are purge-scope selectors: they are only
valid together with `--purge`. Passing one without `--purge` is a hard error
(exit 1) rather than being silently ignored, since `--site` also reads as an
abbreviation of the unrelated `--site-url` flag and misreading it that way
could publish to the wrong site.

It never runs automatically - the SpinupWP plugin already purges nginx on
ordinary content updates, and a publish purges the post's own URL at
Cloudflare's edge (see "Cloudflare" below). Reach for it when a change bypassed that, most notably after
MSLS translation linking: those links are written with `wp eval` and
`update_option`, which never fires `save_post`, so the sibling-language pages
keep serving a stale language switcher. `--purge --file` clears only the page
you name, so use `--site` or `--network` after linking translations.

Add `--test` to print the commands without running them. A failure on one site
is reported and the remaining sites are still purged; the exit code is 1 if any
target failed.

### Cloudflare

After nginx, `--purge` purges Cloudflare's edge cache on every zone the token
can see. A purge of a URL the edge does not hold is harmless, so zones that do
not cache HTML are purged too rather than detected and skipped. nginx goes
first: the other way round, a request between the two steps would put nginx's
old copy back at the edge.

| Scope                     | Cloudflare purge                                     |
|---------------------------|------------------------------------------------------|
| `--file <path>`           | `files`: the post's live permalink (`wp post get`)   |
| `--site` at a host's root | `hosts`: that host                                   |
| `--site` under a path     | `prefixes`: `<host>/<path>/`                         |
| `--network`               | `hosts`: each distinct host once                     |

The permalink comes from WordPress, not the repo layout: a custom post type
can be served at a different path than its content folder. A purge by URL
clears that exact URL only; Cloudflare keys on the query string, so
`?utm_...` copies stay until they expire.

A publish also purges at the edge: when WordPress answers with
`status: publish`, wp-post purges the post's URL from that reply. This matters
on a zone that caches HTML (nanopo.st keeps a 4-hour edge copy), where nothing
else clears the edge on a save. Drafts, scheduled and private posts are not
purged. If the edge purge fails, the post is still live: the summary JSON gets
`edge_purge_failure`, stderr gets a warning, and the exit code stays 0, because
callers read a non-zero exit as a failed publish. `wp-post --purge --file <path>`
retries the purge; `--purge` on its own does exit 1 when a purge fails. Other pages that list the post
(home page, archives) are not purged.

The zone is looked up from the host, then each parent domain. A host with no
zone in the account is reported and skipped, not counted as a failure.

The token is read from `CLOUDFLARE_PURGE_TOKEN`, or, when that is unset (as in
systemd units), from `~/.config/cloudflare/purge-token` (the bare token on one
line, mode 600). It needs Zone - Cache Purge - Purge and Zone - Zone - Read.
`CLOUDFLARE_API_TOKEN` is never read. With no token, the Cloudflare step is
skipped with a note and the exit code is not affected.

## Claude Code Skill

This repo includes a [Claude Code](https://docs.anthropic.com/en/docs/claude-code) skill that teaches Claude how to publish and update posts using wp-post - covering frontmatter authoring, format selection, callouts, and the create-then-update-local-file loop.

`install.sh` installs the skill into `.claude/skills/wp-post/` **of the directory you run it from**, so each content project gets its own copy:

```bash
cd ~/projects/my-content-site
~/projects/wp-poster/install.sh
```

The CLI half is system-wide and idempotent, so re-running from another project only adds the skill there. Then use `/wp-post`, or just ask Claude to publish a file to WordPress.

The skill is copied, not symlinked. Editing `skills/wp-post/SKILL.md` does not change any installed copy until you re-run `install.sh` in that project.

Re-running also removes installs from the two mechanisms this replaces - a user-level `~/.claude/skills/wp-post/` and a marketplace-installed `wp-poster@ediblesites` plugin - since a stale copy silently teaches Claude the old behaviour.
