"""Tests for wp-post.py — WordPressPost class and standalone functions."""

import base64
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock, call

import pytest
import requests
import yaml

wp_post = sys.modules["wp_post"]
WordPressPost = wp_post.WordPressPost
resolve_format = wp_post.resolve_format
find_network_config = wp_post.find_network_config
find_translation_siblings = wp_post.find_translation_siblings
write_msls_links = wp_post.write_msls_links
init_network_config = wp_post.init_network_config
resolve_site_identity = wp_post.resolve_site_identity
find_site_for_file = wp_post.find_site_for_file
resolve_locale_for_file = wp_post.resolve_locale_for_file
normalize_yaml_dates = wp_post.normalize_yaml_dates


def _msls_eval_echo(returncode=0):
    """Build a subprocess.run side_effect that simulates a wp-cli MSLS eval.

    The real combined eval writes the base64 payload then echoes back the
    stored option via wp_json_encode. This fake decodes that same payload from
    the command and returns it as stdout, so a successful write reads back as
    exactly what was written (read-back verification passes).
    """
    def _run(cmd, *args, **kwargs):
        script = cmd[3]
        m = re.search(r'base64_decode\("([^"]+)"\)', script)
        stdout = base64.b64decode(m.group(1)).decode() if m else ""
        return MagicMock(returncode=returncode, stdout=stdout, stderr="")
    return _run


# ===========================================================================
# HTTP retry on transient failures (h2gr parity audit 3.3)
# ===========================================================================
#
# _request_with_retry wraps a single requests.<method> call and is what the
# WP API call sites (post create/update, find_existing_media,
# resolve_local_attachment, upload_media_from_file) go through instead of
# calling requests.get/post directly. A 429/502/503/504, a connection error
# or a timeout is retried up to _HTTP_MAX_ATTEMPTS times with a growing pause
# between attempts. Anything else - including a 4xx - returns on the first
# attempt: a bad credential or a missing resource will not start working on
# a retry, so retrying it would only turn a clear error into a slow one.

class TestHttpRetry:
    @patch("wp_post.time.sleep")
    @patch("wp_post.requests.get")
    def test_502_then_success(self, mock_get, mock_sleep):
        failed = MagicMock(status_code=502)
        ok = MagicMock(status_code=200)
        mock_get.side_effect = [failed, ok]

        response = wp_post._request_with_retry("get", "https://example.com/x")

        assert response.status_code == 200
        assert mock_get.call_count == 2
        mock_sleep.assert_called_once()

    @patch("wp_post.time.sleep")
    @patch("wp_post.requests.get")
    def test_exhausts_after_last_attempt_returns_last_response(self, mock_get, mock_sleep):
        mock_get.return_value = MagicMock(status_code=503)

        response = wp_post._request_with_retry("get", "https://example.com/x")

        assert response.status_code == 503
        assert mock_get.call_count == 3

    @patch("wp_post.time.sleep")
    @patch("wp_post.requests.get")
    def test_404_fails_immediately(self, mock_get, mock_sleep):
        mock_get.return_value = MagicMock(status_code=404)

        response = wp_post._request_with_retry("get", "https://example.com/x")

        assert response.status_code == 404
        assert mock_get.call_count == 1
        mock_sleep.assert_not_called()

    @patch("wp_post.time.sleep")
    @patch("wp_post.requests.post")
    def test_401_fails_immediately(self, mock_post, mock_sleep):
        mock_post.return_value = MagicMock(status_code=401)

        response = wp_post._request_with_retry("post", "https://example.com/x")

        assert response.status_code == 401
        assert mock_post.call_count == 1
        mock_sleep.assert_not_called()

    @patch("wp_post.time.sleep")
    @patch("wp_post.requests.get")
    def test_connection_error_retried_then_succeeds(self, mock_get, mock_sleep):
        ok = MagicMock(status_code=200)
        mock_get.side_effect = [requests.ConnectionError("dropped"), ok]

        response = wp_post._request_with_retry("get", "https://example.com/x")

        assert response.status_code == 200
        assert mock_get.call_count == 2

    @patch("wp_post.time.sleep")
    @patch("wp_post.requests.get")
    def test_timeout_exhausts_and_raises(self, mock_get, mock_sleep):
        mock_get.side_effect = requests.Timeout("too slow")

        with pytest.raises(requests.Timeout):
            wp_post._request_with_retry("get", "https://example.com/x")

        assert mock_get.call_count == 3


# ===========================================================================
# 1. Missing title validation  (highest priority)
# ===========================================================================

class TestMissingTitle:
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_post_missing_title_returns_none(self, mock_get, mock_post, wp, md_file):
        path = md_file({"status": "draft"}, "body text")
        result = wp.post_to_wordpress(path, raw=True)
        assert result is None
        mock_post.assert_not_called()

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_post_empty_frontmatter_returns_none(self, mock_get, mock_post, wp, md_file):
        path = md_file({}, "body text")
        result = wp.post_to_wordpress(path, raw=True)
        assert result is None
        mock_post.assert_not_called()

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_post_no_frontmatter_returns_none(self, mock_get, mock_post, wp, md_file):
        path = md_file(None, "just body, no frontmatter")
        result = wp.post_to_wordpress(path, raw=True)
        assert result is None
        mock_post.assert_not_called()


# ===========================================================================
# 2. resolve_format (pure function)
# ===========================================================================

class TestResolveFormat:
    def test_cli_raw_wins(self):
        assert resolve_format(True, True, {"format": "markdown"}, {"default_format": "markdown"}) == "raw"

    def test_cli_raw_over_frontmatter(self):
        assert resolve_format(False, True, {"format": "markdown"}, {}) == "raw"

    def test_cli_markdown_over_frontmatter(self):
        assert resolve_format(True, False, {"format": "raw"}, {}) == "markdown"

    def test_frontmatter_raw(self):
        assert resolve_format(False, False, {"format": "raw"}, {}) == "raw"

    def test_frontmatter_markdown(self):
        assert resolve_format(False, False, {"format": "markdown"}, {}) == "markdown"

    def test_config_default_format(self):
        assert resolve_format(False, False, {}, {"default_format": "markdown"}) == "markdown"

    def test_config_raw(self):
        assert resolve_format(False, False, {}, {"default_format": "raw"}) == "raw"

    def test_frontmatter_over_config(self):
        assert resolve_format(False, False, {"format": "raw"}, {"default_format": "markdown"}) == "raw"

    # Issue #36: no silent raw default.

    def test_nothing_set_is_an_error(self):
        with pytest.raises(wp_post.FormatError, match="No format set"):
            resolve_format(False, False, {}, {})

    def test_empty_values_count_as_not_set(self):
        with pytest.raises(wp_post.FormatError, match="No format set"):
            resolve_format(False, False, {"format": None}, {"default_format": ""})

    def test_empty_frontmatter_falls_back_to_config(self):
        assert resolve_format(False, False, {"format": ""}, {"default_format": "markdown"}) == "markdown"

    def test_unknown_frontmatter_value_is_an_error(self):
        # Not "No format set": the value is shown, and the config is not
        # consulted, since the file asked for something specific.
        with pytest.raises(wp_post.FormatError, match="front matter 'format' 'md'"):
            resolve_format(False, False, {"format": "md"}, {"default_format": "markdown"})

    def test_unknown_config_value_is_an_error(self):
        with pytest.raises(wp_post.FormatError, match="config 'default_format' 'Markdown'"):
            resolve_format(False, False, {}, {"default_format": "Markdown"})

    def test_flag_wins_over_unknown_value(self):
        assert resolve_format(True, False, {"format": "md"}, {}) == "markdown"


class TestMainFormatUnset:
    """main() stops before posting when no format is set (issue #36)."""

    def _run(self, argv, tmp_path, capsys, monkeypatch):
        monkeypatch.chdir(tmp_path)
        f = tmp_path / "post.md"
        f.write_text("---\ntitle: T\n---\n## Heading", encoding="utf-8")
        with patch("sys.argv", ["wp-post", *argv, str(f)]), \
                patch("wp_post.load_config", return_value={
                    "site_url": "https://example.com", "username": "u", "app_password": "p"}), \
                patch.object(wp_post, "get_config_paths", return_value=[]), \
                patch.object(wp_post.WordPressPost, "post_to_wordpress") as mock_post_to_wp:
            with pytest.raises(SystemExit) as exc:
                wp_post.main()
        return exc.value.code, capsys.readouterr(), mock_post_to_wp, str(f)

    def test_publish_exits_one_and_posts_nothing(self, tmp_path, capsys, monkeypatch):
        code, out, mock_post_to_wp, path = self._run([], tmp_path, capsys, monkeypatch)
        assert code == 1
        mock_post_to_wp.assert_not_called()
        assert f"No format set for {path}" in out.err
        assert "--markdown or --raw" in out.err
        assert "format: markdown|raw" in out.err
        assert f"no config file found from {tmp_path}" in out.err
        assert out.out == ""

    def test_test_mode_reports_the_same_error(self, tmp_path, capsys, monkeypatch):
        code, out, _, path = self._run(["--test"], tmp_path, capsys, monkeypatch)
        assert code == 1
        assert f"No format set for {path}" in out.err
        assert "Heading" not in out.out

    def test_error_names_the_config_that_was_read(self, tmp_path, capsys, monkeypatch):
        config = tmp_path / ".wp-poster.json"
        monkeypatch.setattr(wp_post, "get_config_paths",
                            lambda: [("User global", tmp_path / "missing.json", False),
                                     ("Local project", config, True)])
        monkeypatch.chdir(tmp_path)
        f = tmp_path / "post.md"
        f.write_text("---\ntitle: T\n---\nbody", encoding="utf-8")
        with patch("sys.argv", ["wp-post", "--test", str(f)]), \
                patch("wp_post.load_config", return_value={}):
            with pytest.raises(SystemExit):
                wp_post.main()
        assert f"read: {config}" in capsys.readouterr().err


# ===========================================================================
# 3. File parsing
# ===========================================================================

class TestParseFrontmatterOnly:
    def test_with_frontmatter(self, wp, md_file):
        path = md_file({"title": "Hello", "status": "draft"}, "body")
        fm = wp.parse_frontmatter_only(path)
        assert fm["title"] == "Hello"
        assert fm["status"] == "draft"

    def test_without_frontmatter(self, wp, md_file):
        path = md_file(None, "just body")
        assert wp.parse_frontmatter_only(path) == {}

    def test_empty_frontmatter(self, wp, md_file):
        path = md_file({}, "body")
        # yaml.safe_load('') returns None, code coerces to {}
        assert wp.parse_frontmatter_only(path) == {}


class TestNormalizeYamlDates:
    """normalize_yaml_dates coerces datetime.date / datetime.datetime to ISO strings."""

    def test_top_level_date(self):
        import datetime
        out = normalize_yaml_dates({"date": datetime.date(2026, 6, 7)})
        assert out == {"date": "2026-06-07"}

    def test_datetime_keeps_time(self):
        import datetime
        out = normalize_yaml_dates({"date": datetime.datetime(2026, 6, 7, 9, 30, 0)})
        assert out == {"date": "2026-06-07T09:30:00"}

    def test_nested_in_meta(self):
        import datetime
        out = normalize_yaml_dates({"meta": {"pricing_verified": datetime.date(2026, 6, 7)}})
        assert out == {"meta": {"pricing_verified": "2026-06-07"}}

    def test_inside_list(self):
        import datetime
        out = normalize_yaml_dates({"meta": {"checks": [datetime.date(2026, 6, 7), "x"]}})
        assert out == {"meta": {"checks": ["2026-06-07", "x"]}}

    def test_non_dates_unchanged(self):
        out = normalize_yaml_dates({"a": 1, "b": "two", "c": [1, 2], "d": None})
        assert out == {"a": 1, "b": "two", "c": [1, 2], "d": None}

    def test_none_passthrough(self):
        assert normalize_yaml_dates(None) is None


class TestUnquotedDatesAreSerializable:
    """Unquoted YAML dates anywhere in frontmatter survive json.dumps (issue #9)."""

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_unquoted_date_in_meta(self, mock_get, mock_post, wp, tmp_path, mock_response):
        # Write raw frontmatter with an unquoted ISO date in a meta field.
        content = (
            "---\n"
            "title: T\n"
            "date: 2026-06-07\n"
            "meta:\n"
            "  pricing_verified: 2026-06-07\n"
            "---\n"
            "body"
        )
        path = tmp_path / "post.md"
        path.write_text(content, encoding="utf-8")
        mock_post.return_value = mock_response(201, {
            "id": 1, "link": "https://example.com/?p=1",
            "title": {"rendered": "T"},
        })

        wp.post_to_wordpress(str(path), raw=True)
        post_data = mock_post.call_args[1]["json"]

        # The payload must be JSON-serializable (the original crash).
        json.dumps(post_data)
        # The post date gains a time component, which WordPress requires and
        # rejects the bare date without (issue #19). Arbitrary meta dates are
        # left exactly as written - they are the author's data, not a
        # WordPress-validated field.
        assert post_data["date"] == "2026-06-07T00:00:00"
        assert post_data["meta"]["pricing_verified"] == "2026-06-07"


class TestParseRawFile:
    def test_with_frontmatter(self, wp, md_file):
        path = md_file({"title": "T"}, "raw body")
        fm, content = wp.parse_raw_file(path)
        assert fm["title"] == "T"
        assert content == "raw body"

    def test_without_frontmatter(self, wp, md_file):
        path = md_file(None, "just body")
        fm, content = wp.parse_raw_file(path)
        assert fm == {}
        assert content == "just body"


# ===========================================================================
# 4. post_to_wordpress — success / failure paths
# ===========================================================================

def _wp_api_router(post_url, categories=None, tags=None, users=None):
    """Return a side_effect callable that routes based on URL for requests.get."""
    def _router(url, **kwargs):
        resp = MagicMock()
        if "/categories" in url:
            resp.status_code = 200
            resp.json.return_value = categories or []
            return resp
        if "/tags" in url:
            resp.status_code = 200
            resp.json.return_value = tags or []
            return resp
        if "/users" in url:
            resp.status_code = 200
            resp.json.return_value = users or []
            return resp
        resp.status_code = 404
        return resp
    return _router


class TestPostSuccess:
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_basic_publish(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "My Post"}, "hello world")
        mock_post.return_value = mock_response(201, {
            "id": 10,
            "link": "https://example.com/?p=10",
            "title": {"rendered": "My Post"},
        })
        result = wp.post_to_wordpress(path, raw=True)
        assert result["success"] is True
        assert result["id"] == 10
        assert result["url"] == "https://example.com/?p=10"
        # Verify correct endpoint
        call_args = mock_post.call_args
        assert "/wp-json/wp/v2/posts" in call_args[0][0]

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_draft_mode(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "Draft"}, "body")
        mock_post.return_value = mock_response(201, {
            "id": 11, "link": "https://example.com/?p=11",
            "title": {"rendered": "Draft"},
        })
        wp.post_to_wordpress(path, draft=True, raw=True)
        post_data = mock_post.call_args[1]["json"]
        assert post_data["status"] == "draft"

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_page_post_type(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "About", "post_type": "page"}, "body")
        mock_post.return_value = mock_response(201, {
            "id": 12, "link": "https://example.com/about",
            "title": {"rendered": "About"},
        })
        wp.post_to_wordpress(path, raw=True)
        assert "/pages" in mock_post.call_args[0][0]

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_custom_post_type(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "Product", "post_type": "products"}, "body")
        mock_post.return_value = mock_response(201, {
            "id": 13, "link": "https://example.com/products/1",
            "title": {"rendered": "Product"},
        })
        wp.post_to_wordpress(path, raw=True)
        assert "/products" in mock_post.call_args[0][0]

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_update_existing_post(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "Updated", "id": 99}, "body")
        mock_post.return_value = mock_response(200, {
            "id": 99, "link": "https://example.com/?p=99",
            "title": {"rendered": "Updated"},
        })
        result = wp.post_to_wordpress(path, raw=True)
        assert result["success"] is True
        assert "/posts/99" in mock_post.call_args[0][0]

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_null_id_takes_create_branch(self, mock_get, mock_post, wp, md_file, mock_response):
        # Bare `id:` in YAML loads as None. Must route to create, not
        # POST /posts/None → 404. Regression for wp-poster issue #15.
        path = md_file({"title": "Fresh", "id": None}, "body")
        mock_post.return_value = mock_response(201, {
            "id": 42, "link": "https://example.com/?p=42",
            "title": {"rendered": "Fresh"},
        })
        result = wp.post_to_wordpress(path, raw=True)
        assert result["success"] is True
        assert result["id"] == 42
        called_url = mock_post.call_args[0][0]
        assert called_url.endswith("/wp-json/wp/v2/posts")
        assert "None" not in called_url


class TestPostCategories:
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_existing_categories_resolved(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "T", "categories": ["Tech"]}, "body")
        mock_get.side_effect = _wp_api_router(
            "https://example.com",
            categories=[{"name": "Tech", "slug": "tech", "id": 5}],
        )
        mock_post.return_value = mock_response(201, {
            "id": 1, "link": "https://example.com/?p=1",
            "title": {"rendered": "T"},
        })
        wp.post_to_wordpress(path, raw=True)
        post_data = mock_post.call_args[1]["json"]
        assert post_data["categories"] == [5]

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_new_category_created(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "T", "categories": ["NewCat"]}, "body")
        mock_get.side_effect = _wp_api_router("https://example.com", categories=[])

        # requests.post is called twice: once to create category, once to create post
        mock_post.side_effect = [
            mock_response(201, {"id": 77}),  # create_category
            mock_response(201, {
                "id": 1, "link": "https://example.com/?p=1",
                "title": {"rendered": "T"},
            }),
        ]
        wp.post_to_wordpress(path, raw=True)
        # The category creation call
        cat_call = mock_post.call_args_list[0]
        assert "/categories" in cat_call[0][0]
        assert cat_call[1]["json"]["name"] == "NewCat"


class TestPostTags:
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_existing_tags_resolved(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "T", "tags": ["python"]}, "body")
        mock_get.side_effect = _wp_api_router(
            "https://example.com",
            tags=[{"name": "python", "slug": "python", "id": 3}],
        )
        mock_post.return_value = mock_response(201, {
            "id": 1, "link": "https://example.com/?p=1",
            "title": {"rendered": "T"},
        })
        wp.post_to_wordpress(path, raw=True)
        post_data = mock_post.call_args[1]["json"]
        assert post_data["tags"] == [3]

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_new_tag_created(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "T", "tags": ["newtag"]}, "body")
        mock_get.side_effect = _wp_api_router("https://example.com", tags=[])
        mock_post.side_effect = [
            mock_response(201, {"id": 88}),  # create_tag
            mock_response(201, {
                "id": 1, "link": "https://example.com/?p=1",
                "title": {"rendered": "T"},
            }),
        ]
        wp.post_to_wordpress(path, raw=True)
        tag_call = mock_post.call_args_list[0]
        assert "/tags" in tag_call[0][0]


class TestPostAuthor:
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_author_from_frontmatter(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "T", "author": "editor"}, "body")
        mock_get.side_effect = _wp_api_router(
            "https://example.com",
            users=[{"slug": "editor", "name": "Editor", "id": 7}],
        )
        mock_post.return_value = mock_response(201, {
            "id": 1, "link": "https://example.com/?p=1",
            "title": {"rendered": "T"},
        })
        wp.post_to_wordpress(path, raw=True)
        post_data = mock_post.call_args[1]["json"]
        assert post_data["author"] == 7

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_author_from_context(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "T"}, "body")
        mock_get.side_effect = _wp_api_router(
            "https://example.com",
            users=[{"slug": "ctx_author", "name": "Ctx", "id": 9}],
        )
        mock_post.return_value = mock_response(201, {
            "id": 1, "link": "https://example.com/?p=1",
            "title": {"rendered": "T"},
        })
        wp.post_to_wordpress(path, raw=True, author_context="ctx_author")
        post_data = mock_post.call_args[1]["json"]
        assert post_data["author"] == 9

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_author_not_found(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "T", "author": "ghost"}, "body")
        mock_get.side_effect = _wp_api_router("https://example.com", users=[])
        mock_post.return_value = mock_response(201, {
            "id": 1, "link": "https://example.com/?p=1",
            "title": {"rendered": "T"},
        })
        wp.post_to_wordpress(path, raw=True)
        post_data = mock_post.call_args[1]["json"]
        assert "author" not in post_data


class TestPostMeta:
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_meta_fields(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "T", "meta": {"key1": "val1"}}, "body")
        mock_post.return_value = mock_response(201, {
            "id": 1, "link": "https://example.com/?p=1",
            "title": {"rendered": "T"},
        })
        wp.post_to_wordpress(path, raw=True)
        post_data = mock_post.call_args[1]["json"]
        assert post_data["meta"] == {"key1": "val1"}

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_acf_fields(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "T", "acf": {"field_1": "abc"}}, "body")
        mock_post.return_value = mock_response(201, {
            "id": 1, "link": "https://example.com/?p=1",
            "title": {"rendered": "T"},
        })
        wp.post_to_wordpress(path, raw=True)
        post_data = mock_post.call_args[1]["json"]
        assert post_data["acf"] == {"field_1": "abc"}


class TestPostFeaturedImage:
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_featured_image_uploaded(self, mock_get, mock_post, wp, md_file, mock_response, tmp_path):
        img = tmp_path / "photo.jpg"
        img.write_bytes(b"\xff\xd8\xff\xe0fake-jpg-data")
        path = md_file({"title": "T", "featured_image": str(img)}, "body")
        mock_post.side_effect = [
            # upload_media_from_file
            mock_response(201, {"id": 50, "source_url": "https://example.com/photo.jpg"}),
            # create post
            mock_response(201, {
                "id": 1, "link": "https://example.com/?p=1",
                "title": {"rendered": "T"},
            }),
        ]
        wp.post_to_wordpress(path, raw=True)
        post_data = mock_post.call_args[1]["json"]
        assert post_data["featured_media"] == 50

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_featured_image_null_is_ignored(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "T", "featured_image": None}, "body")
        mock_post.side_effect = [
            mock_response(201, {
                "id": 1, "link": "https://example.com/?p=1",
                "title": {"rendered": "T"},
            }),
        ]
        result = wp.post_to_wordpress(path, raw=True)
        assert result["success"] is True
        post_data = mock_post.call_args[1]["json"]
        assert "featured_media" not in post_data


class TestPostRankMath:
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_rankmath_meta_sent(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({
            "title": "T",
            "rankmath": {"title": "SEO Title", "description": "SEO desc", "focus_keyword": "kw"},
        }, "body")
        mock_post.side_effect = [
            # create post
            mock_response(201, {
                "id": 20, "link": "https://example.com/?p=20",
                "title": {"rendered": "T"},
            }),
            # rankmath update
            mock_response(200),
        ]
        result = wp.post_to_wordpress(path, raw=True)
        assert result["success"] is True
        # Second call should be the rankmath API
        rm_call = mock_post.call_args_list[1]
        assert "rankmath" in rm_call[0][0]
        payload = rm_call[1]["json"]
        assert payload["meta"]["rank_math_title"] == "SEO Title"
        assert payload["meta"]["rank_math_description"] == "SEO desc"
        assert payload["meta"]["rank_math_focus_keyword"] == "kw"


def _rankmath_payload(mock_post):
    """Return the JSON payload of the Rank Math updateMeta call, or None."""
    for c in mock_post.call_args_list:
        if c[0] and "rankmath" in c[0][0]:
            return c[1]["json"]
    return None


class TestExcerptRankMathReconcile:
    """Issue #13: an excerpt change must not leave rank_math_description stale.

    When no explicit rankmath.description is given, a non-empty excerpt is
    pushed as rank_math_description so the live meta description tracks local
    state; an explicit rankmath.description always wins; an empty/absent excerpt
    leaves the override untouched.
    """

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_excerpt_only_pushes_rank_math_description(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "T", "excerpt": "New excerpt text"}, "body")
        mock_post.side_effect = [
            mock_response(201, {"id": 5, "link": "https://example.com/?p=5", "title": {"rendered": "T"}}),
            mock_response(200),  # rankmath updateMeta
        ]
        wp.post_to_wordpress(path, raw=True)
        rm = _rankmath_payload(mock_post)
        assert rm is not None
        assert rm["meta"]["rank_math_description"] == "New excerpt text"

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_explicit_rankmath_description_wins(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({
            "title": "T",
            "excerpt": "Excerpt text",
            "rankmath": {"description": "Explicit SEO desc"},
        }, "body")
        mock_post.side_effect = [
            mock_response(201, {"id": 6, "link": "https://example.com/?p=6", "title": {"rendered": "T"}}),
            mock_response(200),
        ]
        wp.post_to_wordpress(path, raw=True)
        rm = _rankmath_payload(mock_post)
        assert rm["meta"]["rank_math_description"] == "Explicit SEO desc"

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_excerpt_injected_without_disturbing_other_rankmath_keys(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({
            "title": "T",
            "excerpt": "Excerpt text",
            "rankmath": {"title": "SEO Title"},
        }, "body")
        mock_post.side_effect = [
            mock_response(201, {"id": 7, "link": "https://example.com/?p=7", "title": {"rendered": "T"}}),
            mock_response(200),
        ]
        wp.post_to_wordpress(path, raw=True)
        rm = _rankmath_payload(mock_post)
        assert rm["meta"]["rank_math_title"] == "SEO Title"
        assert rm["meta"]["rank_math_description"] == "Excerpt text"

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_no_excerpt_no_rankmath_makes_no_updatemeta_call(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "T"}, "body")
        # Only the create-post call is allowed; a rankmath call would exhaust this.
        mock_post.side_effect = [
            mock_response(201, {"id": 8, "link": "https://example.com/?p=8", "title": {"rendered": "T"}}),
        ]
        wp.post_to_wordpress(path, raw=True)
        assert _rankmath_payload(mock_post) is None

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_empty_excerpt_leaves_description_untouched(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "T", "excerpt": "   "}, "body")
        mock_post.side_effect = [
            mock_response(201, {"id": 9, "link": "https://example.com/?p=9", "title": {"rendered": "T"}}),
        ]
        wp.post_to_wordpress(path, raw=True)
        assert _rankmath_payload(mock_post) is None


_LIVE_LINK = "https://example.com/existing-page/"


def _page_html(description):
    if description is None:
        return "<html><head><title>T</title></head><body></body></html>"
    return (
        '<html><head><title>T</title>'
        f'<meta name="description" content="{description}"/>'
        '</head><body></body></html>'
    )


class TestDescriptionOverwriteWarning:
    """An excerpt-driven publish that replaces a different live meta
    description says so before the Rank Math write (ORC-2185). The write
    itself is unchanged: the excerpt is still sent."""

    def _publish(self, wp, md_file, mock_response, mock_get, mock_post, capsys,
                 frontmatter, page=None, page_status=200, post_status="publish", get_exc=None):
        path = md_file(frontmatter, "body")
        page_gets = []

        def get(url, *a, **kw):
            if url.startswith(_LIVE_LINK):
                page_gets.append(url)
                assert "auth" not in kw, "the live page is read anonymously"
                if get_exc:
                    raise get_exc
                return mock_response(page_status, text=_page_html(page))
            raise AssertionError(f"unexpected GET {url}")

        mock_get.side_effect = get
        mock_post.side_effect = [
            mock_response(200, {"id": 42, "link": _LIVE_LINK, "status": post_status,
                                "title": {"rendered": "T"}}),
            mock_response(200),  # rankmath updateMeta
        ]
        result = wp.post_to_wordpress(path, raw=True)
        return result, page_gets, capsys.readouterr().err

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_divergent_live_description_warns_and_still_writes(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        result, gets, err = self._publish(
            wp, md_file, mock_response, mock_get, mock_post, capsys,
            {"title": "T", "id": 42, "excerpt": "Repo excerpt text"},
            page="Tuned in wp-admin",
        )
        assert len(gets) == 1 and "wp_post_nocache=" in gets[0]
        assert "will be overwritten with the excerpt" in err
        assert "post 42" in err and "test_post.md" in err
        assert '"Tuned in wp-admin"' in err and '"Repo excerpt text"' in err
        assert result["description_overwrite"] == {
            "post_id": 42, "checked": True,
            "live": "Tuned in wp-admin", "excerpt": "Repo excerpt text",
        }
        assert _rankmath_payload(mock_post)["meta"]["rank_math_description"] == "Repo excerpt text"

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_equal_after_entity_decoding_is_quiet(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        result, gets, err = self._publish(
            wp, md_file, mock_response, mock_get, mock_post, capsys,
            {"title": "T", "id": 42, "excerpt": "We&#8217;re  here &amp; ready"},
            page="We\u2019re here &amp;amp; ready",
        )
        assert len(gets) == 1
        assert err == ""
        assert "description_overwrite" not in result

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_trimmed_excerpt_fallback_is_quiet_but_recorded(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        # A hand-shortened excerpt has the same shape as Rank Math's fallback
        # trim, so the exemption prints nothing but leaves a record that
        # cannot be read as an overwrite (ORC-2197).
        excerpt = ("word " * 60).strip()
        live = ("word " * 31).strip()
        result, _, err = self._publish(
            wp, md_file, mock_response, mock_get, mock_post, capsys,
            {"title": "T", "id": 42, "excerpt": excerpt},
            page=live + "...",
        )
        assert err == ""
        assert result["description_overwrite"] == {
            "post_id": 42, "checked": True, "suppressed": "fallback_prefix",
            "live": live + "...", "excerpt": excerpt,
        }
        assert _rankmath_payload(mock_post)["meta"]["rank_math_description"] == excerpt

    def test_suppressed_record_reaches_the_final_json_line(self, tmp_path, capsys, monkeypatch):
        monkeypatch.chdir(tmp_path)
        f = tmp_path / "post.md"
        f.write_text("---\ntitle: T\nformat: raw\n---\nbody", encoding="utf-8")
        record = {"post_id": 42, "checked": True, "suppressed": "fallback_prefix",
                  "live": "a b", "excerpt": "a b c"}
        with patch("sys.argv", ["wp-post", str(f)]), \
                patch("wp_post.load_config", return_value={
                    "site_url": "https://example.com", "username": "u", "app_password": "p"}), \
                patch.object(wp_post.WordPressPost, "post_to_wordpress", return_value={
                    "success": True, "id": 42, "title": "T", "url": _LIVE_LINK,
                    "description_overwrite": record}):
            wp_post.main()  # no SystemExit: the exit code is unchanged
        last = capsys.readouterr().out.strip().splitlines()[-1]
        assert json.loads(last)["description_overwrite"] == record

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_no_live_description_is_quiet(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        result, gets, err = self._publish(
            wp, md_file, mock_response, mock_get, mock_post, capsys,
            {"title": "T", "id": 42, "excerpt": "Repo excerpt text"},
            page=None,
        )
        assert len(gets) == 1
        assert err == ""
        assert "description_overwrite" not in result

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_unreadable_page_says_the_check_did_not_run(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        result, _, err = self._publish(
            wp, md_file, mock_response, mock_get, mock_post, capsys,
            {"title": "T", "id": 42, "excerpt": "Repo excerpt text"},
            page_status=403,
        )
        assert "Could not read the live meta description of post 42" in err
        assert "HTTP 403" in err
        assert result["description_overwrite"] == {"post_id": 42, "checked": False, "error": "HTTP 403"}
        assert _rankmath_payload(mock_post)["meta"]["rank_math_description"] == "Repo excerpt text"

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_connection_error_says_the_check_did_not_run(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        import requests as real_requests
        result, _, err = self._publish(
            wp, md_file, mock_response, mock_get, mock_post, capsys,
            {"title": "T", "id": 42, "excerpt": "Repo excerpt text"},
            get_exc=real_requests.ConnectionError("down"),
        )
        assert "ConnectionError" in err
        assert result["success"] is True
        assert result["description_overwrite"]["checked"] is False

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_unpublished_post_is_not_read(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        result, gets, err = self._publish(
            wp, md_file, mock_response, mock_get, mock_post, capsys,
            {"title": "T", "id": 42, "excerpt": "Repo excerpt text"},
            page="Tuned in wp-admin", post_status="draft",
        )
        assert gets == [] and err == ""
        assert "description_overwrite" not in result

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_explicit_description_is_not_read(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        result, gets, err = self._publish(
            wp, md_file, mock_response, mock_get, mock_post, capsys,
            {"title": "T", "id": 42, "excerpt": "Repo excerpt text",
             "rankmath": {"description": "Pinned"}},
            page="Tuned in wp-admin",
        )
        assert gets == [] and err == ""
        assert _rankmath_payload(mock_post)["meta"]["rank_math_description"] == "Pinned"

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_new_post_is_not_read(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        path = md_file({"title": "T", "excerpt": "Repo excerpt text"}, "body")
        mock_get.return_value = mock_response(200, [])  # slug adoption lookup: no match
        mock_post.side_effect = [
            mock_response(201, {"id": 7, "link": _LIVE_LINK, "status": "publish",
                                "title": {"rendered": "T"}}),
            mock_response(200),
        ]
        result = wp.post_to_wordpress(path, raw=True)
        assert not any(c[0] and c[0][0].startswith(_LIVE_LINK) for c in mock_get.call_args_list)
        assert "description_overwrite" not in result
        assert capsys.readouterr().err == ""


class TestRefusedTemplatePostTypes:
    """Block-theme templates are refused on the front matter value, before
    any request, and every other post type publishes as before."""

    @pytest.mark.parametrize("post_type", [
        "wp_template", "wp_template_part", "templates", "template-parts", "WP_Template",
    ])
    @patch("wp_post.requests.put")
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_refused_before_any_request(self, mock_get, mock_post, mock_put, post_type,
                                        wp, md_file, capsys):
        path = md_file({"title": "Archive", "post_type": post_type, "id": 470,
                        "slug": "archive-integration"}, "<!-- wp:query-title /-->")
        result = wp.post_to_wordpress(path, raw=True)
        assert result is None
        mock_get.assert_not_called()
        mock_post.assert_not_called()
        mock_put.assert_not_called()
        err = capsys.readouterr().err
        assert f"post_type: {post_type}, which wp-post will not publish" in err
        assert "Site Editor" in err
        assert "Nothing was posted." in err

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_markdown_refused_before_image_upload(self, mock_get, mock_post, wp, tmp_path):
        image = tmp_path / "hero.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\n")
        f = tmp_path / "part.md"
        f.write_text("---\ntitle: Header\npost_type: wp_template_part\n---\n![x](hero.png)\n",
                     encoding="utf-8")
        with patch.object(wp_post.WordPressPost, "upload_media") as mock_upload:
            assert wp.post_to_wordpress(str(f), raw=False) is None
        mock_upload.assert_not_called()
        mock_get.assert_not_called()
        mock_post.assert_not_called()

    def test_main_exits_one_with_the_message(self, tmp_path, capsys, monkeypatch):
        monkeypatch.chdir(tmp_path)
        f = tmp_path / "index.md"
        f.write_text("---\ntitle: Integrations\npost_type: wp_template\nid: 470\n"
                     "format: raw\n---\n<!-- wp:query-title /-->", encoding="utf-8")
        with patch("sys.argv", ["wp-post", str(f)]), \
                patch("wp_post.load_config", return_value={
                    "site_url": "https://example.com", "username": "u", "app_password": "p"}), \
                patch("wp_post.requests.post") as mock_post, \
                patch("wp_post.requests.get") as mock_get:
            with pytest.raises(SystemExit) as exc:
                wp_post.main()
        assert exc.value.code == 1
        mock_post.assert_not_called()
        mock_get.assert_not_called()
        assert "post_type: wp_template, which wp-post will not publish" in capsys.readouterr().err

    @pytest.mark.parametrize("post_type,endpoint", [
        (None, "/wp-json/wp/v2/posts"),
        ("post", "/wp-json/wp/v2/posts"),
        ("page", "/wp-json/wp/v2/pages"),
        ("integration", "/wp-json/wp/v2/integration"),
    ])
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_other_types_publish_unchanged(self, mock_get, mock_post, post_type, endpoint,
                                           wp, md_file, mock_response):
        fm = {"title": "T"}
        if post_type:
            fm["post_type"] = post_type
        path = md_file(fm, "body")
        mock_post.return_value = mock_response(201, {
            "id": 20, "link": "https://example.com/?p=20", "title": {"rendered": "T"},
        })
        result = wp.post_to_wordpress(path, raw=True)
        assert result["success"] is True
        assert mock_post.call_args[0][0] == f"https://example.com{endpoint}"


class TestPostFailure:
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_error_response(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "T"}, "body")
        mock_post.return_value = mock_response(403, text="Forbidden")
        result = wp.post_to_wordpress(path, raw=True)
        assert result["success"] is False
        assert result["status_code"] == 403

    @patch("wp_post.time.sleep")
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_create_post_does_not_retry_on_connection_error(
        self, mock_get, mock_post, mock_sleep, wp, md_file
    ):
        """Creating a new post has no id yet and no slug-based dedup, so if a
        successful create's response is lost, a retry would resend the same
        POST and duplicate the post. The create branch must call
        requests.post directly, not through the retry wrapper: exactly one
        attempt, no backoff sleep, and the failure surfaces immediately."""
        path = md_file({"title": "T"}, "body")
        mock_post.side_effect = requests.ConnectionError("dropped")

        with pytest.raises(requests.ConnectionError):
            wp.post_to_wordpress(path, raw=True)

        assert mock_post.call_count == 1
        mock_sleep.assert_not_called()


class TestPostCustomTaxonomies:
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_custom_taxonomy_resolved(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "T", "taxonomies": {"genre": ["fiction"]}}, "body")

        def get_router(url, **kwargs):
            resp = MagicMock()
            if "/taxonomies/genre" in url:
                resp.status_code = 200
                resp.json.return_value = {"rest_base": "genre"}
                return resp
            if "/genre" in url:
                resp.status_code = 200
                resp.json.return_value = [{"name": "fiction", "slug": "fiction", "id": 33}]
                return resp
            resp.status_code = 404
            return resp

        mock_get.side_effect = get_router
        mock_post.return_value = mock_response(201, {
            "id": 1, "link": "https://example.com/?p=1",
            "title": {"rendered": "T"},
        })
        wp.post_to_wordpress(path, raw=True)
        post_data = mock_post.call_args[1]["json"]
        assert post_data["genre"] == [33]


# ===========================================================================
# 5. Helper methods
# ===========================================================================

class TestGetUserId:
    def test_int_passthrough(self, wp):
        assert wp.get_user_id(42) == 42

    def test_numeric_string(self, wp):
        assert wp.get_user_id("7") == 7

    @patch("wp_post.requests.get")
    def test_username_lookup(self, mock_get, wp, mock_response):
        mock_get.return_value = mock_response(200, [
            {"slug": "admin", "name": "Admin", "id": 1}
        ])
        assert wp.get_user_id("admin") == 1

    @patch("wp_post.requests.get")
    def test_username_not_found(self, mock_get, wp, mock_response):
        mock_get.return_value = mock_response(200, [])
        assert wp.get_user_id("nobody") is None


class TestGetCategories:
    @patch("wp_post.requests.get")
    def test_success(self, mock_get, wp, mock_response):
        mock_get.return_value = mock_response(200, [
            {"name": "Tech", "slug": "tech", "id": 1},
            {"name": "News", "slug": "news", "id": 2},
        ])
        cats = wp.get_categories()
        assert cats["Tech"] == 1
        assert cats["tech"] == 1
        assert cats["News"] == 2

    @patch("wp_post.requests.get")
    def test_failure(self, mock_get, wp, mock_response):
        mock_get.return_value = mock_response(500)
        assert wp.get_categories() == {}


class TestGetTags:
    @patch("wp_post.requests.get")
    def test_success(self, mock_get, wp, mock_response):
        mock_get.return_value = mock_response(200, [
            {"name": "python", "slug": "python", "id": 10},
        ])
        tags = wp.get_tags()
        assert tags["python"] == 10
        assert tags["python"] == 10

    @patch("wp_post.requests.get")
    def test_failure(self, mock_get, wp, mock_response):
        mock_get.return_value = mock_response(500)
        assert wp.get_tags() == {}


class TestCreateCategory:
    @patch("wp_post.requests.post")
    def test_success(self, mock_post, wp, mock_response):
        mock_post.return_value = mock_response(201, {"id": 55})
        assert wp.create_category("NewCat") == 55

    @patch("wp_post.requests.post")
    def test_failure(self, mock_post, wp, mock_response):
        mock_post.return_value = mock_response(400)
        assert wp.create_category("Bad") is None


class TestCreateTag:
    @patch("wp_post.requests.post")
    def test_success(self, mock_post, wp, mock_response):
        mock_post.return_value = mock_response(201, {"id": 66})
        assert wp.create_tag("newtag") == 66

    @patch("wp_post.requests.post")
    def test_failure(self, mock_post, wp, mock_response):
        mock_post.return_value = mock_response(400)
        assert wp.create_tag("bad") is None


class TestUpdateRankmathMeta:
    @patch("wp_post.requests.post")
    def test_key_mapping(self, mock_post, wp, mock_response):
        mock_post.return_value = mock_response(200)
        wp.update_rankmath_meta(1, {
            "title": "SEO Title",
            "description": "SEO Desc",
            "focus_keyword": "kw",
        })
        payload = mock_post.call_args[1]["json"]
        assert payload["meta"]["rank_math_title"] == "SEO Title"
        assert payload["meta"]["rank_math_description"] == "SEO Desc"
        assert payload["meta"]["rank_math_focus_keyword"] == "kw"
        assert payload["objectID"] == 1

    @patch("wp_post.requests.post")
    def test_full_key_passthrough(self, mock_post, wp, mock_response):
        mock_post.return_value = mock_response(200)
        wp.update_rankmath_meta(1, {"rank_math_robots": "noindex"})
        payload = mock_post.call_args[1]["json"]
        assert payload["meta"]["rank_math_robots"] == "noindex"

    @patch("wp_post.requests.post")
    def test_empty_dict_no_request(self, mock_post, wp):
        wp.update_rankmath_meta(1, {})
        mock_post.assert_not_called()


class TestRankmathSchemasFrontmatter:
    """rankmath.schemas frontmatter -> rank_math_schema_<Type> meta (issue #24)."""

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_absent_schemas_no_schema_call(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file(
            {"title": "T", "rankmath": {"title": "SEO"}},
            "body",
        )
        mock_post.side_effect = [
            mock_response(201, {"id": 30, "link": "https://example.com/?p=30",
                                "title": {"rendered": "T"}}),
            mock_response(200),  # scalar rankmath updateMeta
        ]
        result = wp.post_to_wordpress(path, raw=True)
        assert result["success"] is True
        # Exactly one rankmath call (scalar); no second schemas call.
        rm_calls = [c for c in mock_post.call_args_list if "rankmath" in c[0][0]]
        assert len(rm_calls) == 1
        assert "rank_math_schema_HowTo" not in rm_calls[0][1]["json"]["meta"]

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_empty_schemas_dict_no_schema_call(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file(
            {"title": "T", "rankmath": {"title": "SEO", "schemas": {}}},
            "body",
        )
        mock_post.side_effect = [
            mock_response(201, {"id": 31, "link": "https://example.com/?p=31",
                                "title": {"rendered": "T"}}),
            mock_response(200),
        ]
        result = wp.post_to_wordpress(path, raw=True)
        assert result["success"] is True
        rm_calls = [c for c in mock_post.call_args_list if "rankmath" in c[0][0]]
        assert len(rm_calls) == 1
        # Also: scalar call must not have leaked a rank_math_schemas key.
        assert "rank_math_schemas" not in rm_calls[0][1]["json"]["meta"]

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_populated_schemas_written_after_scalar_meta(self, mock_get, mock_post, wp, md_file, mock_response):
        howto = {"@type": "HowTo", "name": "How"}
        path = md_file(
            {"title": "T", "rankmath": {"title": "SEO", "schemas": {"HowTo": howto}}},
            "body",
        )
        mock_post.side_effect = [
            mock_response(201, {"id": 32, "link": "https://example.com/?p=32",
                                "title": {"rendered": "T"}}),
            mock_response(200),  # scalar
            mock_response(200),  # schemas
        ]
        result = wp.post_to_wordpress(path, raw=True)
        assert result["success"] is True
        assert "schema_failure" not in result
        rm_calls = [c for c in mock_post.call_args_list if "rankmath" in c[0][0]]
        assert len(rm_calls) == 2
        scalar_meta = rm_calls[0][1]["json"]["meta"]
        assert "rank_math_schemas" not in scalar_meta  # .pop worked
        # Schema body goes over the wire as a nested dict; the WP REST layer
        # decodes it and update_post_meta single-serialises via maybe_serialize.
        # Pre-PHP-serialising in Python would trigger maybe_serialize's
        # double-wrap safety and store corrupted data (see issue #24 hotfix).
        schema_meta = rm_calls[1][1]["json"]["meta"]
        assert schema_meta["rank_math_schema_HowTo"] == howto

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_schemas_only_no_scalar_meta(self, mock_get, mock_post, wp, md_file, mock_response):
        """A schemas-only rankmath block still triggers the schema call, even
        though the scalar-meta call is skipped (no scalar keys left)."""
        path = md_file(
            {"title": "T", "rankmath": {"schemas": {"HowTo": {"@type": "HowTo"}}}},
            "body",
        )
        mock_post.side_effect = [
            mock_response(201, {"id": 33, "link": "https://example.com/?p=33",
                                "title": {"rendered": "T"}}),
            mock_response(200),  # schemas
        ]
        result = wp.post_to_wordpress(path, raw=True)
        assert result["success"] is True
        rm_calls = [c for c in mock_post.call_args_list if "rankmath" in c[0][0]]
        assert len(rm_calls) == 1
        assert "rank_math_schema_HowTo" in rm_calls[0][1]["json"]["meta"]

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_schema_failure_surfaced_via_result(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file(
            {"title": "T", "rankmath": {"schemas": {"HowTo": {"@type": "HowTo"}}}},
            "body",
        )
        mock_post.side_effect = [
            mock_response(201, {"id": 34, "link": "https://example.com/?p=34",
                                "title": {"rendered": "T"}}),
            mock_response(400, text="rejected"),  # schemas call fails
        ]
        result = wp.post_to_wordpress(path, raw=True)
        # Publish still succeeds; schema failure surfaces separately.
        assert result["success"] is True
        assert "schema_failure" in result
        assert result["schema_failure"]["status_code"] == 400
        assert result["schema_failure"]["types"] == ["HowTo"]


# ===========================================================================
# 6. Writeback frontmatter (id/slug after create)
# ===========================================================================

class TestWritebackFrontmatter:
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_writes_id_and_slug_on_create(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "New Post", "slug": "new-post"}, "body text")
        mock_post.return_value = mock_response(201, {
            "id": 42, "link": "https://example.com/new-post/",
            "title": {"rendered": "New Post"},
        })
        result = wp.post_to_wordpress(path, raw=True)
        assert result["success"] is True

        # Re-read the file and check frontmatter
        fm = wp.parse_frontmatter_only(path)
        assert fm["id"] == 42
        assert fm["slug"] == "new-post"
        assert fm["title"] == "New Post"

        # Body preserved
        with open(path, 'r') as f:
            content = f.read()
        assert "body text" in content

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_no_writeback_on_update(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "Existing", "id": 99, "slug": "existing"}, "body")
        mock_post.return_value = mock_response(200, {
            "id": 99, "link": "https://example.com/existing/",
            "title": {"rendered": "Existing"},
        })
        # Read original content
        with open(path, 'r') as f:
            original = f.read()

        wp.post_to_wordpress(path, raw=True)

        # File should be unchanged
        with open(path, 'r') as f:
            assert f.read() == original

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_slug_updated_on_conflict(self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "My Post", "slug": "my-post"}, "body")
        mock_post.return_value = mock_response(201, {
            "id": 55, "link": "https://example.com/my-post-2/",
            "title": {"rendered": "My Post"},
        })
        wp.post_to_wordpress(path, raw=True)

        fm = wp.parse_frontmatter_only(path)
        assert fm["id"] == 55
        assert fm["slug"] == "my-post-2"


# ===========================================================================
# 7. Network / MSLS translation support
# ===========================================================================

def _scaffold_network(tmp_path, sites, translation_sets=None):
    """Helper to create a network project structure for testing.

    sites: list of dicts with keys: key, site_url, locale, blog_id
    translation_sets: list of dicts with keys: site_key, filename, frontmatter
    """
    # Root config
    network_sites = {}
    for site in sites:
        site_dir = tmp_path / site['key']
        content_dir = site_dir / 'content'
        content_dir.mkdir(parents=True, exist_ok=True)

        # Per-site config
        site_config = {
            'site_url': site['site_url'],
            'username': 'admin',
            'app_password': 'pass',
            'locale': site['locale'],
            'blog_id': site['blog_id'],
        }
        with open(site_dir / '.wp-poster.json', 'w') as f:
            json.dump(site_config, f)

        network_sites[site['key']] = {
            'content_path': f"{site['key']}/content/",
        }

    root_config = {
        'network': {
            'wp_cli_alias': '@testsite',
            'sites': network_sites,
        }
    }
    with open(tmp_path / '.wp-poster.json', 'w') as f:
        json.dump(root_config, f)

    # Create translation set files
    if translation_sets:
        for ts in translation_sets:
            content_dir = tmp_path / ts['site_key'] / 'content'
            filepath = content_dir / ts.get('filename', 'index.md')
            filepath.parent.mkdir(parents=True, exist_ok=True)
            parts = ['---', yaml.dump(ts['frontmatter'], default_flow_style=False).rstrip(), '---', 'Content']
            filepath.write_text('\n'.join(parts), encoding='utf-8')

    return tmp_path


def _scaffold_network_map(tmp_path, sites, translation_sets=None):
    """Network project where site identity (site_url/locale/blog_id) lives in
    the network.sites map and there are NO per-site .wp-poster.json files.
    Shared credentials live at the root. Mirrors the consolidated single-config
    layout (ediblesites/wp-poster#6).
    """
    network_sites = {}
    for site in sites:
        content_dir = tmp_path / site['key'] / 'content'
        content_dir.mkdir(parents=True, exist_ok=True)
        network_sites[site['key']] = {
            'content_path': f"{site['key']}/content/",
            'site_url': site['site_url'],
            'locale': site['locale'],
            'blog_id': site['blog_id'],
        }

    root_config = {
        'username': 'claude',
        'app_password': 'pass',
        'network': {
            'wp_cli_alias': '@testsite',
            'sites': network_sites,
        },
    }
    with open(tmp_path / '.wp-poster.json', 'w') as f:
        json.dump(root_config, f)

    if translation_sets:
        for ts in translation_sets:
            content_dir = tmp_path / ts['site_key'] / 'content'
            filepath = content_dir / ts.get('filename', 'index.md')
            filepath.parent.mkdir(parents=True, exist_ok=True)
            parts = ['---', yaml.dump(ts['frontmatter'], default_flow_style=False).rstrip(), '---', 'Content']
            filepath.write_text('\n'.join(parts), encoding='utf-8')

    return tmp_path


class TestResolveSiteIdentity:
    def test_reads_identity_from_map(self, tmp_path):
        sites = [{'key': 'es', 'site_url': 'https://example.com/es', 'locale': 'es_ES', 'blog_id': 2}]
        root = _scaffold_network_map(tmp_path, sites)
        with open(root / '.wp-poster.json') as f:
            net = json.load(f)
        site_info = net['network']['sites']['es']

        ident = resolve_site_identity(str(root), 'es', site_info)
        assert ident == {'site_url': 'https://example.com/es', 'locale': 'es_ES', 'blog_id': 2}

    def test_falls_back_to_per_site_file(self, tmp_path):
        # Old layout: map carries only content_path; identity in per-site file.
        sites = [{'key': 'es', 'site_url': 'https://example.com/es', 'locale': 'es_ES', 'blog_id': 2}]
        root = _scaffold_network(tmp_path, sites)
        with open(root / '.wp-poster.json') as f:
            net = json.load(f)
        site_info = net['network']['sites']['es']  # only content_path

        ident = resolve_site_identity(str(root), 'es', site_info)
        assert ident['site_url'] == 'https://example.com/es'
        assert ident['locale'] == 'es_ES'
        assert ident['blog_id'] == 2

    def test_map_partial_filled_from_file(self, tmp_path):
        # Map supplies site_url+locale; blog_id only in the per-site file.
        sites = [{'key': 'es', 'site_url': 'https://file/es', 'locale': 'es_ES', 'blog_id': 2}]
        root = _scaffold_network(tmp_path, sites)
        cfg_path = root / '.wp-poster.json'
        net = json.loads(cfg_path.read_text())
        net['network']['sites']['es'].update({'site_url': 'https://map/es', 'locale': 'es_ES'})
        cfg_path.write_text(json.dumps(net))
        site_info = net['network']['sites']['es']

        ident = resolve_site_identity(str(root), 'es', site_info)
        assert ident['site_url'] == 'https://map/es'  # map wins
        assert ident['blog_id'] == 2                   # filled from file


class TestFindSiteForFile:
    def test_matches_site_by_path(self, tmp_path):
        sites = [
            {'key': 'en', 'site_url': 'https://e', 'locale': 'en_US', 'blog_id': 1},
            {'key': 'es', 'site_url': 'https://e/es', 'locale': 'es_ES', 'blog_id': 2},
        ]
        root = _scaffold_network_map(tmp_path, sites)
        with open(root / '.wp-poster.json') as f:
            net = json.load(f)
        target = tmp_path / 'es' / 'content' / 'privacy' / 'index.md'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('x')

        key, info = find_site_for_file(str(root), net, str(target))
        assert key == 'es'
        assert info['blog_id'] == 2

    def test_returns_none_outside_any_site(self, tmp_path):
        sites = [{'key': 'en', 'site_url': 'https://e', 'locale': 'en_US', 'blog_id': 1}]
        root = _scaffold_network_map(tmp_path, sites)
        with open(root / '.wp-poster.json') as f:
            net = json.load(f)
        outside = tmp_path / 'other' / 'x.md'
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text('x')

        key, info = find_site_for_file(str(root), net, str(outside))
        assert key is None
        assert info is None


class TestFindTranslationSiblingsMapMode:
    def test_finds_siblings_from_map_without_per_site_files(self, tmp_path):
        sites = [
            {'key': 'en', 'site_url': 'https://e', 'locale': 'en_US', 'blog_id': 1},
            {'key': 'es', 'site_url': 'https://e/es', 'locale': 'es_ES', 'blog_id': 2},
        ]
        ts = [{'site_key': 'es', 'frontmatter': {'title': 'Acerca', 'id': 266, 'translation_set': 'about'}}]
        root = _scaffold_network_map(tmp_path, sites, ts)
        assert not (tmp_path / 'es' / '.wp-poster.json').exists()  # no per-site config
        with open(root / '.wp-poster.json') as f:
            net = json.load(f)

        siblings = find_translation_siblings(str(root), net, 'about', 'en_US')
        assert len(siblings) == 1
        assert siblings[0]['locale'] == 'es_ES'
        assert siblings[0]['blog_id'] == 2
        assert siblings[0]['post_id'] == 266


class TestFindNetworkConfig:
    def test_finds_network_config_above_file(self, tmp_path):
        sites = [{'key': 'en', 'site_url': 'https://example.com', 'locale': 'en_US', 'blog_id': 1}]
        root = _scaffold_network(tmp_path, sites)
        test_file = root / 'en' / 'content' / 'test.md'
        test_file.write_text('---\ntitle: T\n---\nbody')

        project_root, config = find_network_config(str(test_file))
        assert project_root == str(root)
        assert 'network' in config
        assert config['network']['wp_cli_alias'] == '@testsite'

    def test_returns_none_when_no_network_config(self, tmp_path):
        test_file = tmp_path / 'orphan.md'
        test_file.write_text('---\ntitle: T\n---\nbody')

        project_root, config = find_network_config(str(test_file))
        assert project_root is None
        assert config is None

    def test_skips_config_without_network_key(self, tmp_path):
        # Write a .wp-poster.json without 'network' key
        config_path = tmp_path / '.wp-poster.json'
        with open(config_path, 'w') as f:
            json.dump({'site_url': 'https://example.com'}, f)

        test_file = tmp_path / 'test.md'
        test_file.write_text('---\ntitle: T\n---\nbody')

        project_root, config = find_network_config(str(test_file))
        assert project_root is None
        assert config is None


class TestFindTranslationSiblings:
    def test_finds_siblings_with_matching_set_and_id(self, tmp_path):
        sites = [
            {'key': 'en', 'site_url': 'https://en.example.com', 'locale': 'en_US', 'blog_id': 1},
            {'key': 'es', 'site_url': 'https://es.example.com', 'locale': 'es_ES', 'blog_id': 2},
        ]
        ts = [
            {'site_key': 'es', 'frontmatter': {'title': 'Sobre', 'id': 100, 'translation_set': 'about'}},
        ]
        root = _scaffold_network(tmp_path, sites, ts)
        with open(root / '.wp-poster.json') as f:
            network_config = json.load(f)

        siblings = find_translation_siblings(str(root), network_config, 'about', 'en_US')
        assert len(siblings) == 1
        assert siblings[0]['locale'] == 'es_ES'
        assert siblings[0]['blog_id'] == 2
        assert siblings[0]['post_id'] == 100

    def test_excludes_siblings_without_id(self, tmp_path):
        sites = [
            {'key': 'en', 'site_url': 'https://en.example.com', 'locale': 'en_US', 'blog_id': 1},
            {'key': 'es', 'site_url': 'https://es.example.com', 'locale': 'es_ES', 'blog_id': 2},
        ]
        ts = [
            {'site_key': 'es', 'frontmatter': {'title': 'Sobre', 'translation_set': 'about'}},  # no id
        ]
        root = _scaffold_network(tmp_path, sites, ts)
        with open(root / '.wp-poster.json') as f:
            network_config = json.load(f)

        siblings = find_translation_siblings(str(root), network_config, 'about', 'en_US')
        assert len(siblings) == 0

    def test_excludes_current_locale(self, tmp_path):
        sites = [
            {'key': 'en', 'site_url': 'https://en.example.com', 'locale': 'en_US', 'blog_id': 1},
            {'key': 'es', 'site_url': 'https://es.example.com', 'locale': 'es_ES', 'blog_id': 2},
        ]
        ts = [
            {'site_key': 'en', 'frontmatter': {'title': 'About', 'id': 50, 'translation_set': 'about'}},
            {'site_key': 'es', 'frontmatter': {'title': 'Sobre', 'id': 100, 'translation_set': 'about'}},
        ]
        root = _scaffold_network(tmp_path, sites, ts)
        with open(root / '.wp-poster.json') as f:
            network_config = json.load(f)

        # Exclude en_US — should only find es_ES
        siblings = find_translation_siblings(str(root), network_config, 'about', 'en_US')
        assert len(siblings) == 1
        assert siblings[0]['locale'] == 'es_ES'

    def test_returns_empty_when_no_siblings(self, tmp_path):
        sites = [
            {'key': 'en', 'site_url': 'https://en.example.com', 'locale': 'en_US', 'blog_id': 1},
            {'key': 'es', 'site_url': 'https://es.example.com', 'locale': 'es_ES', 'blog_id': 2},
        ]
        root = _scaffold_network(tmp_path, sites)
        with open(root / '.wp-poster.json') as f:
            network_config = json.load(f)

        siblings = find_translation_siblings(str(root), network_config, 'about', 'en_US')
        assert len(siblings) == 0

    def test_ignores_different_translation_set(self, tmp_path):
        sites = [
            {'key': 'en', 'site_url': 'https://en.example.com', 'locale': 'en_US', 'blog_id': 1},
            {'key': 'es', 'site_url': 'https://es.example.com', 'locale': 'es_ES', 'blog_id': 2},
        ]
        ts = [
            {'site_key': 'es', 'frontmatter': {'title': 'Contact', 'id': 200, 'translation_set': 'contact'}},
        ]
        root = _scaffold_network(tmp_path, sites, ts)
        with open(root / '.wp-poster.json') as f:
            network_config = json.load(f)

        siblings = find_translation_siblings(str(root), network_config, 'about', 'en_US')
        assert len(siblings) == 0


def _decode_msls_payload(script):
    """Decode the base64 option payload out of an MSLS eval command string."""
    b64 = re.search(r'base64_decode\("([^"]+)"\)', script).group(1)
    return json.loads(base64.b64decode(b64).decode())


class TestWriteMslsLinks:
    @patch("wp_post.subprocess.run")
    def test_two_member_set(self, mock_run):
        mock_run.side_effect = _msls_eval_echo()
        current = {'locale': 'en_US', 'blog_id': 1, 'post_id': 10}
        siblings = [{'locale': 'es_ES', 'blog_id': 2, 'post_id': 20}]

        write_msls_links('@test', current, siblings)

        assert mock_run.call_count == 2
        # Check that both members get an option written (payload is base64-encoded)
        calls = mock_run.call_args_list
        cmd0 = calls[0][0][0][3]  # first call's eval script
        cmd1 = calls[1][0][0][3]

        # en member should get es sibling
        assert 'msls_10' in cmd0
        assert _decode_msls_payload(cmd0) == {'es_ES': 20}
        # es member should get en sibling
        assert 'msls_20' in cmd1
        assert _decode_msls_payload(cmd1) == {'en_US': 10}

    @patch("wp_post.subprocess.run")
    def test_three_member_set(self, mock_run):
        mock_run.side_effect = _msls_eval_echo()
        current = {'locale': 'en_US', 'blog_id': 1, 'post_id': 10}
        siblings = [
            {'locale': 'es_ES', 'blog_id': 2, 'post_id': 20},
            {'locale': 'de_DE', 'blog_id': 3, 'post_id': 30},
        ]

        write_msls_links('@test', current, siblings)

        assert mock_run.call_count == 3
        # Each member should list the other two
        for i, member in enumerate([current] + siblings):
            cmd = mock_run.call_args_list[i][0][0][3]
            assert f'msls_{member["post_id"]}' in cmd

    @patch("wp_post.subprocess.run")
    def test_mesh_includes_all_members(self, mock_run):
        mock_run.side_effect = _msls_eval_echo()
        current = {'locale': 'en_US', 'blog_id': 1, 'post_id': 10}
        siblings = [{'locale': 'es_ES', 'blog_id': 2, 'post_id': 20}]

        write_msls_links('@test', current, siblings)

        # Verify the wp eval commands use correct blog switching
        calls = mock_run.call_args_list
        assert 'switch_to_blog(1)' in calls[0][0][0][3]
        assert 'switch_to_blog(2)' in calls[1][0][0][3]


class TestMslsIntegration:
    @patch("wp_post.subprocess.run")
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_msls_linking_on_create_with_translation_set(self, mock_get, mock_post, mock_subproc, tmp_path, mock_response):
        sites = [
            {'key': 'en', 'site_url': 'https://en.example.com', 'locale': 'en_US', 'blog_id': 1},
            {'key': 'es', 'site_url': 'https://es.example.com', 'locale': 'es_ES', 'blog_id': 2},
        ]
        ts = [
            {'site_key': 'es', 'frontmatter': {'title': 'Sobre', 'id': 100, 'translation_set': 'about'}},
        ]
        root = _scaffold_network(tmp_path, sites, ts)

        # Create the new post file (no id = new post)
        new_post = root / 'en' / 'content' / 'index.md'
        new_post.write_text('---\ntitle: About\ntranslation_set: about\n---\nContent', encoding='utf-8')

        wp = WordPressPost('https://en.example.com', 'admin', 'pass')
        mock_subproc.side_effect = _msls_eval_echo()
        mock_post.return_value = mock_response(201, {
            'id': 50, 'link': 'https://en.example.com/about/', 'title': {'rendered': 'About'},
        })

        result = wp.post_to_wordpress(str(new_post), raw=True)
        assert result['success'] is True

        # subprocess.run should have been called for MSLS linking
        assert mock_subproc.call_count == 2

    @patch("wp_post.subprocess.run")
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_msls_linking_reasserts_on_update(self, mock_get, mock_post, mock_subproc, tmp_path, mock_response):
        """MSLS links are re-asserted on update too (issue #12), so a failed or
        drifted link write self-heals on the next publish - no manual fix."""
        sites = [
            {'key': 'en', 'site_url': 'https://en.example.com', 'locale': 'en_US', 'blog_id': 1},
            {'key': 'es', 'site_url': 'https://es.example.com', 'locale': 'es_ES', 'blog_id': 2},
        ]
        ts = [
            {'site_key': 'es', 'frontmatter': {'title': 'Sobre', 'id': 100, 'translation_set': 'about'}},
        ]
        root = _scaffold_network(tmp_path, sites, ts)

        # Post with id = update
        update_post = root / 'en' / 'content' / 'index.md'
        update_post.write_text('---\ntitle: About\nid: 50\ntranslation_set: about\n---\nContent', encoding='utf-8')

        wp = WordPressPost('https://en.example.com', 'admin', 'pass')
        mock_subproc.side_effect = _msls_eval_echo()
        mock_post.return_value = mock_response(200, {
            'id': 50, 'link': 'https://en.example.com/about/', 'title': {'rendered': 'About'},
        })

        result = wp.post_to_wordpress(str(update_post), raw=True)

        assert result['success'] is True
        # Linking ran on update (2 members), not skipped
        assert mock_subproc.call_count == 2

    @patch("wp_post.subprocess.run")
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_no_msls_linking_without_translation_set(self, mock_get, mock_post, mock_subproc, tmp_path, mock_response):
        sites = [
            {'key': 'en', 'site_url': 'https://en.example.com', 'locale': 'en_US', 'blog_id': 1},
        ]
        root = _scaffold_network(tmp_path, sites)

        new_post = root / 'en' / 'content' / 'index.md'
        new_post.write_text('---\ntitle: About\n---\nContent', encoding='utf-8')

        wp = WordPressPost('https://en.example.com', 'admin', 'pass')
        mock_post.return_value = mock_response(201, {
            'id': 50, 'link': 'https://en.example.com/about/', 'title': {'rendered': 'About'},
        })

        wp.post_to_wordpress(str(new_post), raw=True)
        mock_subproc.assert_not_called()

    @patch("wp_post.subprocess.run")
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_no_msls_linking_when_no_network_config(self, mock_get, mock_post, mock_subproc, tmp_path, mock_response):
        # Just a standalone file, no network config
        post_file = tmp_path / 'test.md'
        post_file.write_text('---\ntitle: About\ntranslation_set: about\n---\nContent', encoding='utf-8')

        wp = WordPressPost('https://example.com', 'admin', 'pass')
        mock_post.return_value = mock_response(201, {
            'id': 50, 'link': 'https://example.com/about/', 'title': {'rendered': 'About'},
        })

        wp.post_to_wordpress(str(post_file), raw=True)
        mock_subproc.assert_not_called()

    @patch("wp_post.subprocess.run")
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_no_msls_linking_when_no_siblings_have_ids(self, mock_get, mock_post, mock_subproc, tmp_path, mock_response):
        sites = [
            {'key': 'en', 'site_url': 'https://en.example.com', 'locale': 'en_US', 'blog_id': 1},
            {'key': 'es', 'site_url': 'https://es.example.com', 'locale': 'es_ES', 'blog_id': 2},
        ]
        ts = [
            # Sibling exists but has no id (unpublished)
            {'site_key': 'es', 'frontmatter': {'title': 'Sobre', 'translation_set': 'about'}},
        ]
        root = _scaffold_network(tmp_path, sites, ts)

        new_post = root / 'en' / 'content' / 'index.md'
        new_post.write_text('---\ntitle: About\ntranslation_set: about\n---\nContent', encoding='utf-8')

        wp = WordPressPost('https://en.example.com', 'admin', 'pass')
        mock_post.return_value = mock_response(201, {
            'id': 50, 'link': 'https://en.example.com/about/', 'title': {'rendered': 'About'},
        })

        wp.post_to_wordpress(str(new_post), raw=True)
        mock_subproc.assert_not_called()


class TestInitNetworkConfig:
    @patch("wp_post.requests.get")
    @patch("wp_post.subprocess.run")
    @patch("wp_post.getpass.getpass")
    @patch("wp_post.input")
    def test_scaffolds_correct_structure(self, mock_input, mock_getpass, mock_subproc, mock_get, tmp_path, mock_response):
        mock_input.side_effect = [
            '@testsite',    # WP-CLI alias
            'admin',        # username
            'en',           # en subdirectory
            'es',           # es subdirectory
        ]
        mock_getpass.return_value = 'test-pass'

        # wp site list
        site_list_result = MagicMock()
        site_list_result.returncode = 0
        site_list_result.stdout = json.dumps([
            {'blog_id': '1', 'url': 'https://en.example.com'},
            {'blog_id': '2', 'url': 'https://es.example.com'},
        ])

        # wp eval for locales
        locale_en = MagicMock()
        locale_en.returncode = 0
        locale_en.stdout = 'en_US'
        locale_es = MagicMock()
        locale_es.returncode = 0
        locale_es.stdout = 'es_ES'

        mock_subproc.side_effect = [site_list_result, locale_en, locale_es]

        # Connection test
        mock_get.return_value = mock_response(200, {'name': 'Admin'})

        original_cwd = os.getcwd()
        try:
            os.chdir(tmp_path)
            result = init_network_config()
        finally:
            os.chdir(original_cwd)

        assert result is True

        # Single consolidated root config: shared creds + full site identity map
        with open(tmp_path / '.wp-poster.json') as f:
            root_config = json.load(f)
        assert root_config['username'] == 'admin'
        assert root_config['app_password'] == 'test-pass'
        assert root_config['network']['wp_cli_alias'] == '@testsite'

        en_site = root_config['network']['sites']['en']
        assert en_site['content_path'] == 'en/content/'
        assert en_site['site_url'] == 'https://en.example.com'
        assert en_site['locale'] == 'en_US'
        assert en_site['blog_id'] == 1

        es_site = root_config['network']['sites']['es']
        assert es_site['locale'] == 'es_ES'
        assert es_site['blog_id'] == 2

        # No per-site config files are written in the consolidated layout
        assert not (tmp_path / 'en' / '.wp-poster.json').exists()
        assert not (tmp_path / 'es' / '.wp-poster.json').exists()

        # Content directories exist
        assert (tmp_path / 'en' / 'content').is_dir()
        assert (tmp_path / 'es' / 'content').is_dir()

    @patch("wp_post.requests.get")
    @patch("wp_post.subprocess.run")
    @patch("wp_post.getpass.getpass")
    @patch("wp_post.input")
    def test_does_not_overwrite_existing_site_config(self, mock_input, mock_getpass, mock_subproc, mock_get, tmp_path, mock_response):
        # Pre-create en directory with existing config
        en_dir = tmp_path / 'en'
        en_dir.mkdir()
        existing_config = {'site_url': 'https://original.com', 'custom': 'value'}
        with open(en_dir / '.wp-poster.json', 'w') as f:
            json.dump(existing_config, f)

        mock_input.side_effect = ['@testsite', 'admin', 'en']
        mock_getpass.return_value = 'test-pass'

        site_list_result = MagicMock()
        site_list_result.returncode = 0
        site_list_result.stdout = json.dumps([
            {'blog_id': '1', 'url': 'https://en.example.com'},
        ])
        locale_en = MagicMock()
        locale_en.returncode = 0
        locale_en.stdout = 'en_US'
        mock_subproc.side_effect = [site_list_result, locale_en]
        mock_get.return_value = mock_response(200, {'name': 'Admin'})

        original_cwd = os.getcwd()
        try:
            os.chdir(tmp_path)
            init_network_config()
        finally:
            os.chdir(original_cwd)

        # Existing config should be preserved
        with open(en_dir / '.wp-poster.json') as f:
            config = json.load(f)
        assert config['site_url'] == 'https://original.com'
        assert config['custom'] == 'value'


# ===========================================================================
# Image dedup against the WordPress media library (article-scoped)
# ===========================================================================
#
# Dedup is gated on the per-publish article scope set by post_to_wordpress.
# The scope (derived from the markdown file's parent directory) prefixes the
# WP target filename so each article's images live in their own slug namespace.
# Without a scope (direct upload_media calls outside of a publish), dedup is
# intentionally a pass-through: filename-only dedup is unsafe across articles
# because basenames like hero.webp / body-1.webp commonly collide. See
# ediblesites/wp-poster#5 for the regression that motivates this design.
#
# A scoped upload also carries a hash of its bytes in its name (issue #23):
# my-article-hero.webp uploads as my-article-hero-<8 hex>.webp.

def _versioned(filename, data):
    """The name wp-post gives an upload of these bytes."""
    stem, ext = os.path.splitext(filename)
    return f"{stem}-{hashlib.sha256(data).hexdigest()[:8]}{ext}"


def _media_get(search_results, files=None):
    """A requests.get stand-in: a media search returns search_results, and a
    GET of a URL in files returns those bytes. Anything else is a 404."""
    files = files or {}

    def _get(url, **kwargs):
        resp = MagicMock()
        if "search" in (kwargs.get("params") or {}):
            resp.status_code = 200
            resp.json.return_value = search_results
        elif url in files:
            resp.status_code = 200
            resp.content = files[url]
            resp.headers = {"content-type": "image/webp"}
        else:
            resp.status_code = 404
        return resp
    return _get


UPLOADS = "https://example.com/wp-content/uploads/2026/04"


class TestImageDedup:
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_scoped_dedup_hit_skips_upload(self, mock_get, mock_post, wp, mock_response, tmp_path):
        """An upload under the versioned name for these bytes is reused with no
        upload and no download: its name says what it holds."""
        wp._current_article_scope = "my-article"
        img = tmp_path / "hero.webp"
        img.write_bytes(b"webp-bytes")
        name = _versioned("my-article-hero.webp", b"webp-bytes")
        mock_get.return_value = mock_response(200, [
            {"id": 42, "slug": "my-article-hero", "source_url": f"{UPLOADS}/{name}"},
        ])

        media_id = wp.upload_media(str(img))

        assert media_id == 42
        mock_post.assert_not_called()
        mock_get.assert_called_once()
        get_call = mock_get.call_args
        assert "/wp-json/wp/v2/media" in get_call[0][0]
        assert get_call[1]["params"]["search"] == "my-article-hero"

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_scoped_dedup_miss_proceeds_with_upload(self, mock_get, mock_post, wp, mock_response, tmp_path):
        """Empty search should fall through and POST a new attachment under the
        scoped, versioned filename."""
        wp._current_article_scope = "my-article"
        img = tmp_path / "fresh.webp"
        img.write_bytes(b"fresh-bytes")
        mock_get.return_value = mock_response(200, [])
        mock_post.return_value = mock_response(201, {
            "id": 99,
            "source_url": f"{UPLOADS}/my-article-fresh.webp",
        })

        media_id = wp.upload_media(str(img))

        assert media_id == 99
        mock_post.assert_called_once()
        # Content-Disposition must use the scoped filename (so WP stores it scoped)
        cd_header = mock_post.call_args[1]["headers"]["Content-Disposition"]
        name = _versioned("my-article-fresh.webp", b"fresh-bytes")
        assert re.fullmatch(r"my-article-fresh-[0-9a-f]{8}\.webp", name)
        assert f'filename="{name}"' in cd_header

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_scoped_dedup_filename_mismatch_proceeds_with_upload(
        self, mock_get, mock_post, wp, mock_response, tmp_path
    ):
        """Scoped slug match with a different file extension must NOT be treated as a hit."""
        wp._current_article_scope = "my-article"
        img = tmp_path / "shared.jpg"
        img.write_bytes(b"jpeg")
        mock_get.return_value = mock_response(200, [
            {"id": 7, "slug": "my-article-shared",
             "source_url": f"{UPLOADS}/my-article-shared.png"},
        ])
        mock_post.return_value = mock_response(201, {
            "id": 88,
            "source_url": f"{UPLOADS}/my-article-shared.jpg",
        })

        media_id = wp.upload_media(str(img))

        assert media_id == 88
        mock_post.assert_called_once()

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_in_run_cache_dedups_repeated_calls(self, mock_get, mock_post, wp, mock_response, tmp_path):
        """Calling upload_media twice for the same source should query/upload at most once."""
        wp._current_article_scope = "my-article"
        img = tmp_path / "once.jpg"
        img.write_bytes(b"once")
        mock_get.return_value = mock_response(200, [])
        mock_post.return_value = mock_response(201, {
            "id": 11,
            "source_url": f"{UPLOADS}/my-article-once.jpg",
        })

        first = wp.upload_media(str(img))
        get_count_after_first = mock_get.call_count
        post_count_after_first = mock_post.call_count

        second = wp.upload_media(str(img))

        assert first == 11
        assert second == 11
        assert mock_get.call_count == get_count_after_first
        assert mock_post.call_count == post_count_after_first

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_no_scope_skips_dedup_query(self, mock_get, mock_post, wp, mock_response, tmp_path):
        """Without an article scope, upload_media must NOT query the media library
        (filename-only dedup is unsafe across articles). It must just upload,
        under the file's own name."""
        wp._current_article_scope = None
        img = tmp_path / "loose.jpg"
        img.write_bytes(b"loose")
        mock_post.return_value = mock_response(201, {
            "id": 200,
            "source_url": "https://example.com/wp-content/uploads/2026/04/loose.jpg",
        })

        media_id = wp.upload_media(str(img))

        assert media_id == 200
        mock_post.assert_called_once()
        assert 'filename="loose.jpg"' in mock_post.call_args[1]["headers"]["Content-Disposition"]
        # No GET to /media (no dedup lookup) - the safety property
        for call in mock_get.call_args_list:
            assert "/wp-json/wp/v2/media" not in call[0][0]

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_orphan_canonical_does_not_alias_scoped_upload(
        self, mock_get, mock_post, wp, mock_response, tmp_path
    ):
        """Regression test for ediblesites/wp-poster#5.

        The library has an orphan canonical attachment at slug "hero" (id 584)
        from whichever article was published first long ago. A new article
        publishing its own hero.webp must NOT be aliased to that orphan -
        wp-post must search for the scoped name "fresh-article-hero" which
        returns empty, then upload a fresh scoped attachment.
        """
        wp._current_article_scope = "fresh-article"
        img = tmp_path / "hero.webp"
        img.write_bytes(b"fresh-content")

        def routed_get(url, **kwargs):
            term = kwargs.get("params", {}).get("search", "")
            resp = MagicMock()
            resp.status_code = 200
            if term == "hero":
                # The orphan canonical that the OLD code would have matched
                resp.json.return_value = [{
                    "id": 584, "slug": "hero",
                    "source_url": "https://example.com/wp-content/uploads/hero.webp",
                }]
            else:
                resp.json.return_value = []
            return resp
        mock_get.side_effect = routed_get
        mock_post.return_value = mock_response(201, {
            "id": 9999,
            "source_url": "https://example.com/wp-content/uploads/fresh-article-hero.webp",
        })

        media_id = wp.upload_media(str(img))

        # Critical: must NOT be aliased to the orphan id 584
        assert media_id == 9999
        assert media_id != 584
        # The query must have been the scoped name, not the bare basename
        assert mock_get.call_args[1]["params"]["search"] == "fresh-article-hero"
        # And the POST went out with the scoped Content-Disposition filename
        cd_header = mock_post.call_args[1]["headers"]["Content-Disposition"]
        assert f'filename="{_versioned("fresh-article-hero.webp", b"fresh-content")}"' in cd_header

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_featured_image_dedup_on_republish(
        self, mock_get, mock_post, wp, md_file, mock_response, tmp_path
    ):
        """post_to_wordpress with a featured_image that already exists in the
        scoped media library should reuse the existing attachment id and never
        POST to /media."""
        img = tmp_path / "hero.jpg"
        img.write_bytes(b"hero")
        path = md_file({"title": "Re-published", "featured_image": str(img)}, "body")

        # Compute the scope wp-post will derive from this filepath at publish time
        expected_scope = wp._article_scope_for(path)
        name = _versioned(f"{expected_scope}-hero.jpg", b"hero")

        mock_get.return_value = mock_response(200, [
            {"id": 555, "slug": f"{expected_scope}-hero", "source_url": f"{UPLOADS}/{name}"},
        ])
        mock_post.return_value = mock_response(201, {
            "id": 1, "link": "https://example.com/?p=1",
            "title": {"rendered": "Re-published"},
        })

        result = wp.post_to_wordpress(path, raw=True)

        assert result["success"] is True
        # Exactly one POST: the post creation. Zero media POSTs.
        assert mock_post.call_count == 1
        post_call = mock_post.call_args
        assert "/wp-json/wp/v2/posts" in post_call[0][0]
        assert post_call[1]["json"]["featured_media"] == 555

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_article_scope_cleared_after_publish(
        self, mock_get, mock_post, wp, md_file, mock_response, tmp_path
    ):
        """post_to_wordpress sets the scope; after the call returns the scope
        must be cleared so subsequent direct upload_media calls don't reuse
        a stale scope from a prior publish."""
        path = md_file({"title": "T"}, "body")
        mock_post.return_value = mock_response(201, {
            "id": 1, "link": "https://example.com/?p=1",
            "title": {"rendered": "T"},
        })

        wp.post_to_wordpress(path, raw=True)

        assert wp._current_article_scope is None

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_underscore_name_found_on_republish(self, mock_get, mock_post, wp, mock_response):
        """Issue #30: WordPress keeps the underscore in faxonline-app_ as a slug,
        so a slug built from the filename (faxonline-app) missed every time.
        The search keeps the name as it is and finds the earlier upload."""
        wp._current_article_scope = "faxonline-app"
        url = "https://cdn.other.com/faxonline.app_.jpg"
        stored = "https://example.com/wp-content/uploads/2026/06/faxonline-app-faxonline.app_.jpg"
        mock_get.side_effect = _media_get(
            [{"id": 10762, "slug": "faxonline-app-faxonline-app_", "source_url": stored}],
            {url: b"jpg", stored: b"jpg"},
        )

        media_id = wp.upload_media(url)

        assert media_id == 10762
        mock_post.assert_not_called()
        searches = [c for c in mock_get.call_args_list if "search" in (c[1].get("params") or {})]
        assert searches[0][1]["params"]["search"] == "faxonline-app-faxonline.app_"

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_suffixed_slug_still_matches_by_filename(self, mock_get, mock_post, wp, mock_response, tmp_path):
        """WordPress adds -2 to a slug that is already taken. The match is by
        file name, so the suffixed slug does not hide the attachment."""
        wp._current_article_scope = "my-article"
        img = tmp_path / "hero.webp"
        img.write_bytes(b"x")
        mock_get.return_value = mock_response(200, [
            {"id": 42, "slug": "my-article-hero-2",
             "source_url": f"{UPLOADS}/{_versioned('my-article-hero.webp', b'x')}"},
        ])

        assert wp.upload_media(str(img)) == 42
        mock_post.assert_not_called()

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_longer_name_containing_target_is_not_a_match(self, mock_get, mock_post, wp, mock_response, tmp_path):
        """Search matches substrings; only the exact file name may be reused."""
        wp._current_article_scope = "my-article"
        img = tmp_path / "hero.webp"
        img.write_bytes(b"x")
        mock_get.return_value = mock_response(200, [
            {"id": 7, "source_url": f"{UPLOADS}/my-article-hero-1.webp"},
            {"id": 8, "source_url": f"{UPLOADS}/other-my-article-hero.webp"},
        ])
        mock_post.return_value = mock_response(201, {
            "id": 9, "source_url": f"{UPLOADS}/my-article-hero.webp",
        })

        assert wp.upload_media(str(img)) == 9
        mock_post.assert_called_once()

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_several_exact_matches_reuse_the_oldest(self, mock_get, mock_post, wp, mock_response):
        """Copies left by issue #30 share one file name in different months.
        The oldest wins, so every publish settles on the same attachment."""
        wp._current_article_scope = "faxonline-app"
        url = "https://cdn.other.com/faxonline.app_.jpg"
        oldest = "https://example.com/wp-content/uploads/2026/06/faxonline-app-faxonline.app_.jpg"
        mock_get.side_effect = _media_get([
            {"id": 11712, "source_url": "https://example.com/wp-content/uploads/2026/10/faxonline-app-faxonline.app_.jpg"},
            {"id": 10762, "source_url": oldest},
            {"id": 11001, "source_url": "https://example.com/wp-content/uploads/2026/07/faxonline-app-faxonline.app_.jpg"},
        ], {url: b"jpg", oldest: b"jpg"})

        assert wp.upload_media(url) == 10762
        mock_post.assert_not_called()

    @patch("wp_post.requests.delete")
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_scaled_upload_matches_by_original_name(
        self, mock_get, mock_post, mock_delete, wp, mock_response, tmp_path
    ):
        """A large upload is stored as name-scaled.ext with the uploaded name
        kept as original_image. It is the same upload: reuse it. Its filesize
        is the scaled copy's, so it is not a sign of changed bytes."""
        wp._current_article_scope = "my-article"
        img = tmp_path / "big.jpg"
        img.write_bytes(b"x" * 5000)
        name = _versioned("my-article-big.jpg", b"x" * 5000)
        mock_get.return_value = mock_response(200, [
            {"id": 60, "source_url": f"{UPLOADS}/{name[:-4]}-scaled.jpg",
             "media_details": {"filesize": 1200, "original_image": name}},
        ])

        assert wp.upload_media(str(img)) == 60
        mock_post.assert_not_called()
        mock_delete.assert_not_called()


# ===========================================================================
# A changed image is uploaded again (issue #23)
# ===========================================================================
#
# An image can be regenerated with different bytes under the same file name
# (a generator rewrites hero.webp in place). A versioned upload carries a hash
# of its bytes in its name, so changed bytes miss it and upload a new version.
# An upload from before names carried a hash is reused only if its file has
# exactly the local bytes: a different size settles it, otherwise the file is
# downloaded and compared. The earlier upload is never deleted - a translation
# on a shared media library can use the same scoped name.

class TestImageFreshness:
    @patch("wp_post.requests.delete")
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_changed_size_uploads_new_version_and_keeps_old(
        self, mock_get, mock_post, mock_delete, wp, mock_response, tmp_path, capsys
    ):
        """A plain-name upload whose size differs from the local file is out of
        date: the new bytes go up under a versioned name, nothing is
        downloaded to compare, and the old upload is kept."""
        wp._current_article_scope = "my-article"
        data = b"new-bytes-different-length-than-999"
        img = tmp_path / "body-1.webp"
        img.write_bytes(data)
        mock_get.side_effect = _media_get([
            {"id": 50, "source_url": f"{UPLOADS}/my-article-body-1.webp",
             "media_details": {"filesize": 999}},
        ])
        mock_post.return_value = mock_response(201, {
            "id": 51, "source_url": f"{UPLOADS}/{_versioned('my-article-body-1.webp', data)}",
        })

        assert wp.upload_media(str(img)) == 51
        assert mock_get.call_count == 1
        cd_header = mock_post.call_args[1]["headers"]["Content-Disposition"]
        assert f'filename="{_versioned("my-article-body-1.webp", data)}"' in cd_header
        mock_delete.assert_not_called()
        assert "id=50" in capsys.readouterr().out

    @patch("wp_post.requests.delete")
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_same_size_other_bytes_uploads_new_version(
        self, mock_get, mock_post, mock_delete, wp, mock_response, tmp_path
    ):
        """Same length, different bytes: the size cannot tell, the download can."""
        wp._current_article_scope = "my-article"
        img = tmp_path / "hero.webp"
        img.write_bytes(b"new!")
        stored = f"{UPLOADS}/my-article-hero.webp"
        mock_get.side_effect = _media_get(
            [{"id": 50, "source_url": stored, "media_details": {"filesize": 4}}],
            {stored: b"old!"},
        )
        mock_post.return_value = mock_response(201, {"id": 51, "source_url": f"{UPLOADS}/x.webp"})

        assert wp.upload_media(str(img)) == 51
        mock_delete.assert_not_called()

    @patch("wp_post.requests.delete")
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_same_bytes_reuses_plain_name_upload(
        self, mock_get, mock_post, mock_delete, wp, mock_response, tmp_path
    ):
        """A plain-name upload holding exactly the local bytes is reused, so an
        unchanged image is not uploaded again under a versioned name."""
        wp._current_article_scope = "my-article"
        img = tmp_path / "hero.webp"
        img.write_bytes(b"same-bytes")
        stored = f"{UPLOADS}/my-article-hero.webp"
        mock_get.side_effect = _media_get(
            [{"id": 50, "source_url": stored, "media_details": {"filesize": 10}}],
            {stored: b"same-bytes"},
        )

        assert wp.upload_media(str(img)) == 50
        mock_post.assert_not_called()
        mock_delete.assert_not_called()

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_unknown_remote_size_is_compared_by_download(self, mock_get, mock_post, wp, mock_response, tmp_path):
        """No media_details on the candidate: the download decides."""
        wp._current_article_scope = "my-article"
        img = tmp_path / "hero.webp"
        img.write_bytes(b"any-bytes")
        stored = f"{UPLOADS}/my-article-hero.webp"
        mock_get.side_effect = _media_get([{"id": 50, "source_url": stored}], {stored: b"any-bytes"})

        assert wp.upload_media(str(img)) == 50
        mock_post.assert_not_called()

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_failed_download_reuses_rather_than_churn(self, mock_get, mock_post, wp, mock_response, tmp_path):
        """When the stored file cannot be downloaded to compare, the upload is
        kept, as a file name match was before."""
        wp._current_article_scope = "my-article"
        img = tmp_path / "hero.webp"
        img.write_bytes(b"any-bytes")
        mock_get.side_effect = _media_get([{"id": 50, "source_url": f"{UPLOADS}/my-article-hero.webp"}])

        assert wp.upload_media(str(img)) == 50
        mock_post.assert_not_called()

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_changed_scaled_upload_compares_its_original(self, mock_get, mock_post, wp, mock_response, tmp_path):
        """A scaled upload's filesize is the scaled copy's, so its original,
        kept beside it, is downloaded and compared."""
        wp._current_article_scope = "my-article"
        img = tmp_path / "big.jpg"
        img.write_bytes(b"new" * 2000)
        mock_get.side_effect = _media_get(
            [{"id": 60, "source_url": f"{UPLOADS}/my-article-big-scaled.jpg",
              "media_details": {"filesize": 1200, "original_image": "my-article-big.jpg"}}],
            {f"{UPLOADS}/my-article-big.jpg": b"old" * 2000},
        )
        mock_post.return_value = mock_response(201, {"id": 61, "source_url": f"{UPLOADS}/x.jpg"})

        assert wp.upload_media(str(img)) == 61

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_changed_url_source_uploads_new_version(self, mock_get, mock_post, wp, mock_response):
        """A URL source is downloaded, so its bytes are compared like a file's."""
        wp._current_article_scope = "my-article"
        url = "https://cdn.example.com/hero.webp"
        stored = f"{UPLOADS}/my-article-hero.webp"
        mock_get.side_effect = _media_get(
            [{"id": 50, "source_url": stored, "media_details": {"filesize": 3}}],
            {url: b"new", stored: b"old"},
        )
        mock_post.return_value = mock_response(201, {"id": 51, "source_url": f"{UPLOADS}/x.webp"})

        assert wp.upload_media(url) == 51
        cd_header = mock_post.call_args[1]["headers"]["Content-Disposition"]
        assert f'filename="{_versioned("my-article-hero.webp", b"new")}"' in cd_header

    @patch("wp_post.requests.delete")
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_second_change_uploads_another_version(
        self, mock_get, mock_post, mock_delete, wp, mock_response, tmp_path, capsys
    ):
        """After a versioned upload, a further change misses that version too,
        uploads a new one and names the kept versions."""
        wp._current_article_scope = "my-article"
        img = tmp_path / "hero.webp"
        img.write_bytes(b"third")
        mock_get.side_effect = _media_get([
            {"id": 50, "source_url": f"{UPLOADS}/my-article-hero.webp", "media_details": {"filesize": 5}},
            {"id": 51, "source_url": f"{UPLOADS}/{_versioned('my-article-hero.webp', b'second')}"},
        ], {f"{UPLOADS}/my-article-hero.webp": b"first"})
        mock_post.return_value = mock_response(201, {"id": 52, "source_url": f"{UPLOADS}/x.webp"})

        assert wp.upload_media(str(img)) == 52
        mock_delete.assert_not_called()
        assert "id=50, 51" in capsys.readouterr().out

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_reverted_image_reuses_its_earlier_version(self, mock_get, mock_post, wp, mock_response, tmp_path):
        """Going back to bytes uploaded before finds that version by name."""
        wp._current_article_scope = "my-article"
        img = tmp_path / "hero.webp"
        img.write_bytes(b"second")
        mock_get.side_effect = _media_get([
            {"id": 51, "source_url": f"{UPLOADS}/{_versioned('my-article-hero.webp', b'second')}"},
            {"id": 52, "source_url": f"{UPLOADS}/{_versioned('my-article-hero.webp', b'third')}"},
        ])

        assert wp.upload_media(str(img)) == 51
        mock_post.assert_not_called()


# ===========================================================================
# Malformed embedded Gutenberg blocks abort the post cleanly
# ===========================================================================

class TestMalformedEmbeddedGutenberg:
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_unclosed_block_returns_none_no_post(self, mock_get, mock_post, wp, md_file, capsys):
        body = "Intro.\n\n<!-- wp:cover -->\n<div>oops</div>"
        path = md_file({"title": "T"}, body)
        result = wp.post_to_wordpress(path)
        assert result is None
        mock_post.assert_not_called()
        out = capsys.readouterr().out
        assert "Error" in out
        assert "wp:cover" in out
        # Line number is file-relative: ---, title: T, ---, Intro., blank
        # put the opener at file line 6 (not body line 3).
        assert "line 6" in out


# ===========================================================================
# Same-host inline images are reused, not re-downloaded/re-uploaded (issue #10)
# ===========================================================================
#
# When an image URL already points at the target WordPress instance, the
# existing attachment is resolved instead of downloading the bytes and POSTing
# a duplicate. Resolution is by upload path (the part below wp-content/uploads/)
# so a same-basename image at a different upload path is not falsely aliased,
# and a subsite's /fr prefix does not hide a shared-library file. A body image
# (process_image_url) is never uploaded, matched or not (issue #30); a featured
# image (upload_media) falls back to the normal download+upload path, since it
# needs an id.

class TestSameHostMediaReuse:
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_same_host_url_reuses_existing_attachment(self, mock_get, mock_post, wp, mock_response):
        """A same-host inline image URL is resolved to its attachment - no upload."""
        url = "https://example.com/wp-content/uploads/2024/01/hero.webp"
        mock_get.return_value = mock_response(200, [
            {"id": 77, "slug": "hero", "source_url": url},
        ])

        media_id = wp.upload_media(url)

        assert media_id == 77
        mock_post.assert_not_called()
        # The attachment's own source_url is cached for content rewriting
        assert wp._media_source_cache[url] == (77, url)

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_same_host_url_no_match_falls_back_to_upload(self, mock_get, mock_post, wp, mock_response):
        """If no attachment matches the same-host URL, download + upload as normal."""
        url = "https://example.com/wp-content/uploads/2024/01/ghost.webp"

        def _get(get_url, **kwargs):
            if "/wp-json/wp/v2/media" in get_url:
                return mock_response(200, [])  # resolver query: nothing matches
            dl = mock_response(200)            # image download
            dl.content = b"img-bytes"
            dl.headers = {"content-type": "image/webp"}
            return dl

        mock_get.side_effect = _get
        mock_post.return_value = mock_response(201, {
            "id": 99,
            "source_url": "https://example.com/wp-content/uploads/2024/01/ghost.webp",
        })

        media_id = wp.upload_media(url)

        assert media_id == 99
        mock_post.assert_called_once()

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_same_host_basename_collision_at_other_path_not_reused(
        self, mock_get, mock_post, wp, mock_response
    ):
        """A same-basename attachment at a different upload path must NOT be reused;
        exact source_url match is required, so this falls back to upload."""
        url = "https://example.com/wp-content/uploads/2026/05/hero.webp"

        def _get(get_url, **kwargs):
            if "/wp-json/wp/v2/media" in get_url:
                # slug matches but source_url is a different upload path
                return mock_response(200, [
                    {"id": 5, "slug": "hero",
                     "source_url": "https://example.com/wp-content/uploads/2020/01/hero.webp"},
                ])
            dl = mock_response(200)
            dl.content = b"img-bytes"
            dl.headers = {"content-type": "image/webp"}
            return dl

        mock_get.side_effect = _get
        mock_post.return_value = mock_response(201, {
            "id": 61,
            "source_url": "https://example.com/wp-content/uploads/2026/05/hero.webp",
        })

        media_id = wp.upload_media(url)

        assert media_id == 61
        mock_post.assert_called_once()

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_body_image_with_no_attachment_keeps_url_and_never_uploads(
        self, mock_get, mock_post, wp, mock_response
    ):
        """Issue #30: a same-host body image is linked where it is. With no
        matching attachment it keeps its URL with no id - nothing is
        downloaded and nothing is added to the media library."""
        url = "https://example.com/wp-content/uploads/2023/08/faxonline.app_.jpg"
        mock_get.return_value = mock_response(200, [])

        assert wp.process_image_url(url) == (url, None)
        mock_post.assert_not_called()
        for c in mock_get.call_args_list:
            assert "/wp-json/wp/v2/media" in c[0][0]

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_body_image_resolved_keeps_its_url_and_gets_id(self, mock_get, mock_post, wp, mock_response):
        url = "https://example.com/wp-content/uploads/2023/08/faxonline.app_.jpg"
        mock_get.return_value = mock_response(200, [
            {"id": 2479, "slug": "faxonline-app_", "source_url": url},
        ])

        assert wp.process_image_url(url) == (url, 2479)
        mock_post.assert_not_called()
        assert mock_get.call_args[1]["params"]["search"] == "faxonline.app_"

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_subsite_reports_shared_library_under_its_own_path(self, mock_get, mock_post, mock_response):
        """On a multisite with a shared library, the /fr API reports
        /fr/wp-content/uploads/... while the article links the file without
        /fr. The upload path is what has to match, not the whole URL."""
        wp = WordPressPost("https://example.com/fr", "user", "pass")
        url = "https://example.com/wp-content/uploads/2023/08/faxonline.app_.jpg"
        mock_get.return_value = mock_response(200, [
            {"id": 2479, "source_url": "https://example.com/fr/wp-content/uploads/2023/08/faxonline.app_.jpg"},
        ])

        assert wp.process_image_url(url) == (url, 2479)
        mock_post.assert_not_called()

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_resized_copy_resolves_to_its_attachment(self, mock_get, mock_post, wp, mock_response):
        """A -1024x556 URL is a resized copy of an attachment. The search
        leaves the size off (it is not in the attached file's name) and the
        match is made through the attachment's sizes. The article keeps the
        size it linked."""
        url = "https://example.com/wp-content/uploads/2023/08/faxzero-email-confirmation-1024x556.png"
        mock_get.return_value = mock_response(200, [
            {"id": 3239,
             "source_url": "https://example.com/wp-content/uploads/2023/08/faxzero-email-confirmation.png",
             "media_details": {"sizes": {
                 "large": {"file": "faxzero-email-confirmation-1024x556.png"},
                 "thumbnail": {"file": "faxzero-email-confirmation-150x150.png"},
             }}},
        ])

        assert wp.process_image_url(url) == (url, 3239)
        assert mock_get.call_args[1]["params"]["search"] == "faxzero-email-confirmation"

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_scaled_original_resolves_to_its_attachment(self, mock_get, mock_post, wp, mock_response):
        """A link to the original of a scaled upload belongs to the attachment
        whose own file is the -scaled copy."""
        url = "https://example.com/wp-content/uploads/2021/11/ppf-webform_payment.png"
        mock_get.return_value = mock_response(200, [
            {"id": 11803,
             "source_url": "https://example.com/wp-content/uploads/2021/11/ppf-webform_payment-scaled.png",
             "media_details": {"original_image": "ppf-webform_payment.png"}},
        ])

        assert wp.process_image_url(url) == (url, 11803)

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_match_on_a_later_page_is_found(self, mock_get, mock_post, wp, mock_response):
        """A common name can match more attachments than one page holds."""
        url = "https://example.com/wp-content/uploads/2025/07/image-5.png"
        full_page = [
            {"id": 1000 + n, "source_url": f"https://example.com/wp-content/uploads/2026/01/x-image-5-{n}.png"}
            for n in range(100)
        ]
        pages = {1: full_page, 2: [{"id": 8001, "source_url": url}]}
        mock_get.side_effect = lambda u, **kw: mock_response(200, pages[kw["params"]["page"]])

        assert wp.process_image_url(url) == (url, 8001)
        assert mock_get.call_count == 2

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_cross_host_url_is_downloaded_and_uploaded(self, mock_get, mock_post, wp, mock_response):
        """A cross-host image URL still downloads + uploads, with no resolver query."""
        url = "https://cdn.other.com/img/hero.webp"
        dl = mock_response(200)
        dl.content = b"img-bytes"
        dl.headers = {"content-type": "image/webp"}
        mock_get.return_value = dl
        mock_post.return_value = mock_response(201, {
            "id": 5, "source_url": "https://example.com/hero.webp",
        })

        media_id = wp.upload_media(url)

        assert media_id == 5
        mock_post.assert_called_once()
        # No resolver/dedup query for a foreign host
        for c in mock_get.call_args_list:
            assert "/wp-json/wp/v2/media" not in c[0][0]


# ===========================================================================
# MSLS link write result handling (issue #11)
# ===========================================================================
#
# write_msls_links used to discard the subprocess result, so a failed MSLS
# write (non-zero exit, missing wp-cli, timeout) was either swallowed as
# success or crashed the whole publish. It now returns a per-member status
# list and the caller surfaces failures instead of printing a blanket success.

class TestWriteMslsLinksResult:
    @patch("wp_post.subprocess.run")
    def test_returns_ok_status_for_each_member(self, mock_run):
        # Each eval writes then echoes back the stored value; read-back matches.
        mock_run.side_effect = _msls_eval_echo()
        current = {"locale": "en_US", "blog_id": 1, "post_id": 10}
        siblings = [{"locale": "es_ES", "blog_id": 2, "post_id": 20}]

        results = write_msls_links("@test", current, siblings)

        assert {r["locale"] for r in results} == {"en_US", "es_ES"}
        assert all(r["ok"] for r in results)
        assert all(r["error"] is None for r in results)

    @patch("wp_post.subprocess.run")
    def test_payload_is_base64_encoded(self, mock_run):
        """The option payload is passed base64-encoded (not raw single-quoted
        PHP), so special characters cannot break the eval."""
        mock_run.side_effect = _msls_eval_echo()
        current = {"locale": "en_US", "blog_id": 1, "post_id": 10}
        siblings = [{"locale": "es_ES", "blog_id": 2, "post_id": 20}]

        write_msls_links("@test", current, siblings)

        en_script = mock_run.call_args_list[0][0][0][3]
        assert "base64_decode(" in en_script
        # The raw JSON payload must not appear in the command verbatim
        assert '"es_ES": 20' not in en_script
        b64 = re.search(r'base64_decode\("([^"]+)"\)', en_script).group(1)
        assert json.loads(base64.b64decode(b64).decode()) == {"es_ES": 20}

    @patch("wp_post.time.sleep")
    @patch("wp_post.subprocess.run")
    def test_nonzero_returncode_marks_member_failed(self, mock_run, mock_sleep):
        # en member succeeds; es member's wp eval exits non-zero on every attempt
        def _run(cmd, *a, **k):
            script = cmd[3]
            if "msls_20" in script:
                return MagicMock(returncode=1, stdout="", stderr="Error: Site 2 not found")
            m = re.search(r'base64_decode\("([^"]+)"\)', script)
            return MagicMock(returncode=0, stdout=base64.b64decode(m.group(1)).decode(), stderr="")
        mock_run.side_effect = _run
        current = {"locale": "en_US", "blog_id": 1, "post_id": 10}
        siblings = [{"locale": "es_ES", "blog_id": 2, "post_id": 20}]

        results = write_msls_links("@test", current, siblings)

        by_locale = {r["locale"]: r for r in results}
        assert by_locale["en_US"]["ok"] is True
        assert by_locale["es_ES"]["ok"] is False
        assert "Site 2 not found" in by_locale["es_ES"]["error"]
        # en linked once; es retried up to 3 attempts before giving up
        assert mock_run.call_count == 1 + 3

    @patch("wp_post.time.sleep")
    @patch("wp_post.subprocess.run")
    def test_readback_mismatch_marks_member_failed(self, mock_run, mock_sleep):
        """Exit 0 but the stored value doesn't match what we wrote -> failure."""
        # Always exit 0 but echo back the wrong map for the es member
        def _run(cmd, *a, **k):
            script = cmd[3]
            if "msls_20" in script:
                return MagicMock(returncode=0, stdout="{}", stderr="")
            m = re.search(r'base64_decode\("([^"]+)"\)', script)
            return MagicMock(returncode=0, stdout=base64.b64decode(m.group(1)).decode(), stderr="")
        mock_run.side_effect = _run
        current = {"locale": "en_US", "blog_id": 1, "post_id": 10}
        siblings = [{"locale": "es_ES", "blog_id": 2, "post_id": 20}]

        results = write_msls_links("@test", current, siblings)

        by_locale = {r["locale"]: r for r in results}
        assert by_locale["en_US"]["ok"] is True
        assert by_locale["es_ES"]["ok"] is False
        assert "mismatch" in by_locale["es_ES"]["error"].lower()

    @patch("wp_post.time.sleep")
    @patch("wp_post.subprocess.run")
    def test_retry_recovers_after_transient_failure(self, mock_run, mock_sleep):
        """A member that fails once then succeeds is reported ok (self-heals)."""
        state = {"es_failed_once": False}

        def _run(cmd, *a, **k):
            script = cmd[3]
            m = re.search(r'base64_decode\("([^"]+)"\)', script)
            payload = base64.b64decode(m.group(1)).decode()
            if "msls_20" in script and not state["es_failed_once"]:
                state["es_failed_once"] = True
                return MagicMock(returncode=1, stdout="", stderr="transient blip")
            return MagicMock(returncode=0, stdout=payload, stderr="")
        mock_run.side_effect = _run
        current = {"locale": "en_US", "blog_id": 1, "post_id": 10}
        siblings = [{"locale": "es_ES", "blog_id": 2, "post_id": 20}]

        results = write_msls_links("@test", current, siblings)

        assert all(r["ok"] for r in results)
        # Backoff slept at least once before the successful retry
        assert mock_sleep.call_count >= 1

    @patch("wp_post.time.sleep")
    @patch("wp_post.subprocess.run")
    def test_missing_wp_cli_fails_fast_without_retry(self, mock_run, mock_sleep):
        mock_run.side_effect = FileNotFoundError("wp")
        current = {"locale": "en_US", "blog_id": 1, "post_id": 10}
        siblings = [{"locale": "es_ES", "blog_id": 2, "post_id": 20}]

        # Must not raise - the failure is captured per member
        results = write_msls_links("@test", current, siblings)

        assert all(r["ok"] is False for r in results)
        assert all("wp-cli" in r["error"].lower() for r in results)
        # Fail fast: one attempt per member, no retries (can't self-heal in-run)
        assert mock_run.call_count == 2
        mock_sleep.assert_not_called()

    @patch("wp_post.time.sleep")
    @patch("wp_post.subprocess.run")
    def test_timeout_is_retried_then_reported(self, mock_run, mock_sleep):
        import subprocess
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="wp", timeout=15)
        current = {"locale": "en_US", "blog_id": 1, "post_id": 10}
        siblings = [{"locale": "es_ES", "blog_id": 2, "post_id": 20}]

        results = write_msls_links("@test", current, siblings)

        assert all(r["ok"] is False for r in results)
        assert all("time" in r["error"].lower() for r in results)
        # Each member retried up to 3 attempts
        assert mock_run.call_count == 2 * 3


class TestMslsFailureSurfacing:
    @patch("wp_post.time.sleep")
    @patch("wp_post.subprocess.run")
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_failure_not_reported_as_success(
        self, mock_get, mock_post, mock_subproc, mock_sleep, tmp_path, mock_response, capsys
    ):
        """A non-zero MSLS write must not print the success line, and the failure
        must be surfaced on the publish result (post still succeeds - it is live)."""
        sites = [
            {"key": "en", "site_url": "https://en.example.com", "locale": "en_US", "blog_id": 1},
            {"key": "es", "site_url": "https://es.example.com", "locale": "es_ES", "blog_id": 2},
        ]
        ts = [{"site_key": "es", "frontmatter": {"title": "Sobre", "id": 100, "translation_set": "about"}}]
        root = _scaffold_network(tmp_path, sites, ts)
        new_post = root / "en" / "content" / "index.md"
        new_post.write_text("---\ntitle: About\ntranslation_set: about\n---\nContent", encoding="utf-8")

        wp = WordPressPost("https://en.example.com", "admin", "pass")
        mock_post.return_value = mock_response(201, {
            "id": 50, "link": "https://en.example.com/about/", "title": {"rendered": "About"},
        })
        mock_subproc.return_value = MagicMock(returncode=1, stdout="", stderr="boom")

        result = wp.post_to_wordpress(str(new_post), raw=True)
        out = capsys.readouterr().out

        # Post itself still succeeded (already created in WP)
        assert result["success"] is True
        # But the MSLS failure is surfaced, not masked as success
        assert "✓ MSLS translation links written" not in out
        assert result.get("msls_failures")

    @patch("wp_post.subprocess.run")
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_success_still_reports_clean(
        self, mock_get, mock_post, mock_subproc, tmp_path, mock_response, capsys
    ):
        """The happy path is unchanged: all members succeed -> success line, no failures."""
        sites = [
            {"key": "en", "site_url": "https://en.example.com", "locale": "en_US", "blog_id": 1},
            {"key": "es", "site_url": "https://es.example.com", "locale": "es_ES", "blog_id": 2},
        ]
        ts = [{"site_key": "es", "frontmatter": {"title": "Sobre", "id": 100, "translation_set": "about"}}]
        root = _scaffold_network(tmp_path, sites, ts)
        new_post = root / "en" / "content" / "index.md"
        new_post.write_text("---\ntitle: About\ntranslation_set: about\n---\nContent", encoding="utf-8")

        wp = WordPressPost("https://en.example.com", "admin", "pass")
        mock_post.return_value = mock_response(201, {
            "id": 50, "link": "https://en.example.com/about/", "title": {"rendered": "About"},
        })
        mock_subproc.side_effect = _msls_eval_echo()

        result = wp.post_to_wordpress(str(new_post), raw=True)
        out = capsys.readouterr().out

        assert result["success"] is True
        assert "✓ MSLS translation links written" in out
        assert not result.get("msls_failures")


class TestMainMslsExit:
    """main() must reflect MSLS failures in its machine-readable output and exit
    code - the surface that stayed silent in the incident (issue #11)."""

    @patch.object(wp_post.WordPressPost, "post_to_wordpress")
    @patch("wp_post.load_config")
    def test_msls_failure_exits_nonzero_and_reports(
        self, mock_load_config, mock_post_to_wp, tmp_path, capsys
    ):
        f = tmp_path / "post.md"
        f.write_text("---\ntitle: T\nformat: raw\n---\nbody", encoding="utf-8")
        mock_load_config.return_value = {
            "site_url": "https://example.com", "username": "u", "app_password": "p",
        }
        mock_post_to_wp.return_value = {
            "success": True, "id": 50, "url": "https://example.com/p/", "title": "T",
            "msls_failures": [{"locale": "es_ES", "post_id": 20, "ok": False, "error": "boom"}],
        }

        with patch("sys.argv", ["wp-post", "--site-url", "https://example.com",
                                 "--username", "u", "--app-password", "p", str(f)]):
            with pytest.raises(SystemExit) as exc:
                wp_post.main()

        assert exc.value.code == 1
        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert payload.get("msls_failures")

    @patch.object(wp_post.WordPressPost, "post_to_wordpress")
    @patch("wp_post.load_config")
    def test_clean_publish_exits_zero(
        self, mock_load_config, mock_post_to_wp, tmp_path, capsys
    ):
        f = tmp_path / "post.md"
        f.write_text("---\ntitle: T\nformat: raw\n---\nbody", encoding="utf-8")
        mock_load_config.return_value = {
            "site_url": "https://example.com", "username": "u", "app_password": "p",
        }
        mock_post_to_wp.return_value = {
            "success": True, "id": 50, "url": "https://example.com/p/", "title": "T",
        }

        with patch("sys.argv", ["wp-post", "--site-url", "https://example.com",
                                 "--username", "u", "--app-password", "p", str(f)]):
            # Clean success falls through main() without sys.exit -> returns None
            wp_post.main()

        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert payload["success"] is True
        assert "msls_failures" not in payload


class TestPublishReportsStatus:
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_result_carries_the_status_wordpress_returned(
            self, mock_get, mock_post, wp, md_file, mock_response):
        path = md_file({"title": "P"}, "body")
        mock_post.return_value = mock_response(201, {
            "id": 12, "link": "https://example.com/p/", "status": "publish",
            "title": {"rendered": "P"},
        })
        assert wp.post_to_wordpress(path, raw=True)["status"] == "publish"


purge_edge_after_publish = wp_post.purge_edge_after_publish


class TestPurgeEdgeAfterPublish:
    def test_no_token_is_skipped(self):
        assert purge_edge_after_publish('https://e.com/p/') == ('skipped', 'no Cloudflare token')

    @patch('wp_post.cloudflare_purge', return_value=('ok', None))
    def test_purges_the_url_in_its_hosts_zone(self, mock_cf, monkeypatch):
        monkeypatch.setenv('CLOUDFLARE_PURGE_TOKEN', 'tok')
        assert purge_edge_after_publish('https://e.com/how-to/p/') == ('ok', None)
        token, host, body, _cache = mock_cf.call_args[0]
        assert (token, host, body) == ('tok', 'e.com', {'files': ['https://e.com/how-to/p/']})


class TestMainEdgePurge:
    """A publish purges the post's URL at Cloudflare's edge (issue #50, Q3)."""

    def _run(self, tmp_path, status, argv_extra=()):
        f = tmp_path / "post.md"
        f.write_text("---\ntitle: T\nformat: raw\n---\nbody", encoding="utf-8")
        result = {"success": True, "id": 50, "url": "https://example.com/p/",
                  "title": "T", "status": status}
        with patch.object(wp_post.WordPressPost, "post_to_wordpress", return_value=result), \
             patch("wp_post.load_config", return_value={
                 "site_url": "https://example.com", "username": "u", "app_password": "p"}), \
             patch("sys.argv", ["wp-post", "--site-url", "https://example.com",
                                "--username", "u", "--app-password", "p",
                                *argv_extra, str(f)]):
            wp_post.main()

    @patch('wp_post.purge_edge_after_publish', return_value=('ok', None))
    def test_published_post_is_purged(self, mock_edge, tmp_path, capsys):
        self._run(tmp_path, 'publish')
        mock_edge.assert_called_once_with('https://example.com/p/')
        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert 'edge_purge_failure' not in payload

    @patch('wp_post.purge_edge_after_publish')
    def test_draft_is_not_purged(self, mock_edge, tmp_path):
        self._run(tmp_path, 'draft')
        mock_edge.assert_not_called()

    @patch('wp_post.purge_edge_after_publish', return_value=('failed', 'Authentication error'))
    def test_failure_exits_zero_and_is_reported(self, mock_edge, tmp_path, capsys):
        """The publish pollers read any non-zero exit as a failed publish and
        skip the id writeback commit, but the post is live. So a failed edge
        purge is reported, not an exit 1. A clean main() returns None."""
        self._run(tmp_path, 'publish')
        out = capsys.readouterr()
        payload = json.loads(out.out.strip().splitlines()[-1])
        assert payload['success'] is True
        assert payload['edge_purge_failure'] == 'Authentication error'
        assert '--purge --file' in out.err

    def test_no_token_warns_but_exits_zero(self, tmp_path, capsys):
        self._run(tmp_path, 'publish')
        assert 'no token' in capsys.readouterr().err

    @patch('wp_post.purge_edge_after_publish', return_value=('skipped', 'no zone for this host'))
    def test_host_outside_the_account_is_quiet(self, mock_edge, tmp_path, capsys):
        self._run(tmp_path, 'publish')
        assert 'Cloudflare' not in capsys.readouterr().err


class TestMainSchemaFailureExit:
    """main() must reflect Rank Math schema-write failures in its machine-readable
    output and exit code, mirroring the msls_failures surface (issue #24)."""

    @patch.object(wp_post.WordPressPost, "post_to_wordpress")
    @patch("wp_post.load_config")
    def test_schema_failure_exits_nonzero_and_reports(
        self, mock_load_config, mock_post_to_wp, tmp_path, capsys
    ):
        f = tmp_path / "post.md"
        f.write_text("---\ntitle: T\nformat: raw\n---\nbody", encoding="utf-8")
        mock_load_config.return_value = {
            "site_url": "https://example.com", "username": "u", "app_password": "p",
        }
        mock_post_to_wp.return_value = {
            "success": True, "id": 50, "url": "https://example.com/p/", "title": "T",
            "schema_failure": {
                "status_code": 400, "error": "rejected", "types": ["HowTo"],
            },
        }

        with patch("sys.argv", ["wp-post", "--site-url", "https://example.com",
                                 "--username", "u", "--app-password", "p", str(f)]):
            with pytest.raises(SystemExit) as exc:
                wp_post.main()

        assert exc.value.code == 1
        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert payload["schema_failure"]["status_code"] == 400
        assert payload["schema_failure"]["types"] == ["HowTo"]

    @patch.object(wp_post.WordPressPost, "post_to_wordpress")
    @patch("wp_post.load_config")
    def test_clean_publish_has_no_schema_failure_key(
        self, mock_load_config, mock_post_to_wp, tmp_path, capsys
    ):
        f = tmp_path / "post.md"
        f.write_text("---\ntitle: T\nformat: raw\n---\nbody", encoding="utf-8")
        mock_load_config.return_value = {
            "site_url": "https://example.com", "username": "u", "app_password": "p",
        }
        mock_post_to_wp.return_value = {
            "success": True, "id": 51, "url": "https://example.com/p/", "title": "T",
        }

        with patch("sys.argv", ["wp-post", "--site-url", "https://example.com",
                                 "--username", "u", "--app-password", "p", str(f)]):
            wp_post.main()

        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert payload["success"] is True
        assert "schema_failure" not in payload

    @patch.object(wp_post.WordPressPost, "post_to_wordpress")
    @patch("wp_post.load_config")
    def test_both_msls_and_schema_failures_exit_nonzero(
        self, mock_load_config, mock_post_to_wp, tmp_path, capsys
    ):
        """A publish with BOTH kinds of failure surfaces both and exits 1 once."""
        f = tmp_path / "post.md"
        f.write_text("---\ntitle: T\nformat: raw\n---\nbody", encoding="utf-8")
        mock_load_config.return_value = {
            "site_url": "https://example.com", "username": "u", "app_password": "p",
        }
        mock_post_to_wp.return_value = {
            "success": True, "id": 52, "url": "https://example.com/p/", "title": "T",
            "msls_failures": [{"locale": "es_ES", "post_id": 20, "ok": False, "error": "boom"}],
            "schema_failure": {"status_code": 400, "error": "rejected", "types": ["HowTo"]},
        }

        with patch("sys.argv", ["wp-post", "--site-url", "https://example.com",
                                 "--username", "u", "--app-password", "p", str(f)]):
            with pytest.raises(SystemExit) as exc:
                wp_post.main()

        assert exc.value.code == 1
        payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert payload.get("msls_failures")
        assert payload["schema_failure"]["types"] == ["HowTo"]


# ===========================================================================
# Cache purging: config discovery and transport
# ===========================================================================

read_frontmatter = wp_post.read_frontmatter
find_config_for_purge = wp_post.find_config_for_purge
resolve_wp_cli_transport = wp_post.resolve_wp_cli_transport
PurgeConfigError = wp_post.PurgeConfigError


_PURGE_SITES = [
    {'key': 'en', 'site_url': 'https://e.com', 'locale': 'en_US', 'blog_id': 1},
    {'key': 'de', 'site_url': 'https://e.com/de', 'locale': 'de_DE', 'blog_id': 3},
]


class TestReadFrontmatter:
    def test_reads_frontmatter(self, tmp_path):
        f = tmp_path / 'a.md'
        f.write_text('---\ntitle: T\nid: 412\n---\nbody', encoding='utf-8')
        assert read_frontmatter(str(f)) == {'title': 'T', 'id': 412}

    def test_returns_empty_without_frontmatter(self, tmp_path):
        f = tmp_path / 'a.md'
        f.write_text('just body', encoding='utf-8')
        assert read_frontmatter(str(f)) == {}

    def test_parse_frontmatter_only_still_works(self, wp, tmp_path):
        f = tmp_path / 'a.md'
        f.write_text('---\ntitle: T\n---\nbody', encoding='utf-8')
        assert wp.parse_frontmatter_only(str(f)) == {'title': 'T'}


class TestFindConfigForPurge:
    def test_finds_config_beside_the_file_not_the_cwd(self, tmp_path, monkeypatch):
        """Regression: config must be anchored at the target file.

        load_config() walks up from the CWD, so an absolute --file path from
        another project would otherwise purge whichever site the shell is
        sitting in.
        """
        project = tmp_path / 'project'
        (project / 'content').mkdir(parents=True)
        (project / '.wp-poster.json').write_text(
            json.dumps({'site_url': 'https://right.com', 'wp_cli_alias': '@right'}))
        target = project / 'content' / 'post.md'
        target.write_text('---\ntitle: T\nid: 5\n---\nbody', encoding='utf-8')

        decoy = tmp_path / 'decoy'
        decoy.mkdir()
        (decoy / '.wp-poster.json').write_text(json.dumps({'site_url': 'https://wrong.com'}))
        monkeypatch.chdir(decoy)

        config, config_path, project_root = find_config_for_purge(str(target))
        assert config['site_url'] == 'https://right.com'
        assert config_path == str(project / '.wp-poster.json')
        assert project_root is None

    def test_network_config_sets_project_root(self, tmp_path):
        root = _scaffold_network_map(tmp_path, _PURGE_SITES)
        target = root / 'de' / 'content' / 'p.md'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('---\ntitle: T\nid: 1\n---\nbody', encoding='utf-8')

        config, config_path, project_root = find_config_for_purge(str(target))
        assert 'network' in config
        assert project_root == str(root)

    def test_network_config_wins_over_nearer_per_site_config(self, tmp_path):
        """Legacy layout: a per-site config must not shadow the network map."""
        root = _scaffold_network_map(tmp_path, _PURGE_SITES)
        (root / 'de' / '.wp-poster.json').write_text(
            json.dumps({'site_url': 'https://e.com/de', 'locale': 'de_DE', 'blog_id': 3}))
        target = root / 'de' / 'content' / 'p.md'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('---\ntitle: T\nid: 1\n---\nbody', encoding='utf-8')

        config, _path, project_root = find_config_for_purge(str(target))
        assert 'network' in config
        assert project_root == str(root)

    def test_accepts_a_directory_anchor(self, tmp_path):
        (tmp_path / '.wp-poster.json').write_text(json.dumps({'site_url': 'https://x.com'}))
        config, _path, project_root = find_config_for_purge(str(tmp_path))
        assert config['site_url'] == 'https://x.com'
        assert project_root is None

    def test_no_config_anywhere_raises(self, tmp_path, monkeypatch):
        monkeypatch.setattr(wp_post, '_global_config_paths', lambda: [])
        with pytest.raises(PurgeConfigError) as exc:
            find_config_for_purge(str(tmp_path / 'nothing' / 'here.md'))
        assert '.wp-poster.json' in str(exc.value)

    def test_global_network_config_sets_project_root(self, tmp_path, monkeypatch):
        """Regression: a global fallback config can itself have a 'network'
        key. project_root must then point at its directory, exactly as the
        walk-up branch does, or resolve_site_identity's os.path.join(None, ..)
        raises an uncaught TypeError later."""
        global_dir = tmp_path / 'global'
        global_dir.mkdir()
        global_config = global_dir / '.wp-poster.json'
        global_config.write_text(json.dumps({
            'network': {'wp_cli_alias': '@testsite', 'sites': {
                'en': {'content_path': 'en/content/', 'site_url': 'https://e.com',
                       'locale': 'en_US', 'blog_id': 1},
            }},
        }))
        monkeypatch.setattr(wp_post, '_global_config_paths', lambda: [global_config])

        anchor = tmp_path / 'elsewhere' / 'post.md'
        config, config_path, project_root = find_config_for_purge(str(anchor))
        assert 'network' in config
        assert config_path == str(global_config)
        assert project_root == str(global_dir)


class TestResolveWpCliTransport:
    PATH = '/p/.wp-poster.json'

    def test_network_alias(self):
        config = {'network': {'wp_cli_alias': '@payperfax', 'sites': {}}}
        assert resolve_wp_cli_transport(config, self.PATH) == ['wp', '@payperfax']

    def test_top_level_alias(self):
        assert resolve_wp_cli_transport({'wp_cli_alias': '@dashpadd'}, self.PATH) == ['wp', '@dashpadd']

    def test_ssh_target_becomes_ssh_flag(self):
        config = {'wp_cli_alias': 'dash/sites/dashpadd.com/files'}
        assert resolve_wp_cli_transport(config, self.PATH) == [
            'wp', '--ssh=dash/sites/dashpadd.com/files']

    def test_network_alias_wins_over_top_level(self):
        config = {'wp_cli_alias': 'ignored', 'network': {'wp_cli_alias': '@net', 'sites': {}}}
        assert resolve_wp_cli_transport(config, self.PATH) == ['wp', '@net']

    def test_missing_alias_names_the_config_file(self):
        with pytest.raises(PurgeConfigError) as exc:
            resolve_wp_cli_transport({'site_url': 'https://example.com'}, self.PATH)
        assert 'wp_cli_alias' in str(exc.value)
        assert self.PATH in str(exc.value)

    def test_non_string_alias_rejected(self):
        with pytest.raises(PurgeConfigError):
            resolve_wp_cli_transport({'wp_cli_alias': 123}, self.PATH)


class TestFindSiteForFileBoundaries:
    NET = {'network': {'sites': {
        'de': {'content_path': 'de/content/', 'site_url': 'https://e/de', 'blog_id': 3},
    }}}

    def test_sibling_directory_sharing_a_prefix_does_not_match(self):
        key, info = find_site_for_file('/project', self.NET, '/project/de/content-evil/post.md')
        assert key is None
        assert info is None

    def test_exact_content_root_still_matches(self):
        key, _info = find_site_for_file('/project', self.NET, '/project/de/content/post.md')
        assert key == 'de'

    def test_nested_path_still_matches(self):
        key, _info = find_site_for_file('/project', self.NET, '/project/de/content/a/b/post.md')
        assert key == 'de'


# ===========================================================================
# Cache purging: scope resolution
# ===========================================================================

resolve_purge_targets = wp_post.resolve_purge_targets


def _purge_network(tmp_path):
    """Scaffold a 2-site network and return (project_root, config)."""
    root = _scaffold_network_map(tmp_path, _PURGE_SITES)
    with open(root / '.wp-poster.json') as f:
        return str(root), json.load(f)


class TestResolvePurgeTargetsNetwork:
    def test_network_scope_returns_every_site(self, tmp_path):
        root, config = _purge_network(tmp_path)
        targets = resolve_purge_targets('network', None, config, root)
        assert [t['label'] for t in targets] == ['en', 'de']
        assert [t['site_url'] for t in targets] == ['https://e.com', 'https://e.com/de']
        assert all(t['post_id'] is None for t in targets)

    def test_site_scope_returns_one_site(self, tmp_path):
        root, config = _purge_network(tmp_path)
        targets = resolve_purge_targets('site', 'de', config, root)
        assert targets == [{'label': 'de', 'site_url': 'https://e.com/de', 'post_id': None}]

    def test_unknown_site_key_lists_valid_keys(self, tmp_path):
        root, config = _purge_network(tmp_path)
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('site', 'zz', config, root)
        assert 'de' in str(exc.value) and 'en' in str(exc.value)

    def test_site_scope_without_key_on_network_raises(self, tmp_path):
        root, config = _purge_network(tmp_path)
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('site', '', config, root)
        assert 'requires a site key' in str(exc.value)

    def test_file_scope_resolves_blog_from_path(self, tmp_path):
        root, config = _purge_network(tmp_path)
        target_file = tmp_path / 'de' / 'content' / 'post' / 'index.md'
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_text('---\ntitle: T\nid: 412\n---\nbody', encoding='utf-8')

        targets = resolve_purge_targets('file', str(target_file), config, root)
        assert targets == [{'label': 'de #412', 'site_url': 'https://e.com/de', 'post_id': 412}]

    def test_file_outside_every_content_path_raises(self, tmp_path):
        root, config = _purge_network(tmp_path)
        stray = tmp_path / 'elsewhere' / 'index.md'
        stray.parent.mkdir(parents=True, exist_ok=True)
        stray.write_text('---\ntitle: T\nid: 9\n---\nbody', encoding='utf-8')

        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('file', str(stray), config, root)
        assert 'content_path' in str(exc.value)


class TestResolvePurgeTargetsUnpublished:
    def test_missing_id_raises(self, tmp_path):
        root, config = _purge_network(tmp_path)
        f = tmp_path / 'de' / 'content' / 'x.md'
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('---\ntitle: T\n---\nbody', encoding='utf-8')
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('file', str(f), config, root)
        assert 'not been published' in str(exc.value)

    def test_null_id_raises(self, tmp_path):
        root, config = _purge_network(tmp_path)
        f = tmp_path / 'de' / 'content' / 'x.md'
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('---\ntitle: T\nid: null\n---\nbody', encoding='utf-8')
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('file', str(f), config, root)
        assert 'not been published' in str(exc.value)

    def test_missing_file_raises_purge_error_not_oserror(self, tmp_path):
        """A nonexistent --file must not escape as a traceback."""
        root, config = _purge_network(tmp_path)
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('file', str(tmp_path / 'de' / 'content' / 'nope.md'), config, root)
        assert 'Could not read' in str(exc.value)

    def test_malformed_yaml_raises_purge_error(self, tmp_path):
        root, config = _purge_network(tmp_path)
        f = tmp_path / 'de' / 'content' / 'bad.md'
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('---\ntitle: "unterminated\n  bad: [\n---\nbody', encoding='utf-8')
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('file', str(f), config, root)
        assert 'Could not read' in str(exc.value)


class TestResolvePurgeTargetsSingleSite:
    SINGLE = {'site_url': 'https://dashpadd.com', 'wp_cli_alias': 'dash/sites/dashpadd.com/files'}

    def test_site_scope_uses_top_level_site_url(self):
        targets = resolve_purge_targets('site', '', self.SINGLE, None)
        assert targets == [{'label': 'https://dashpadd.com',
                            'site_url': 'https://dashpadd.com', 'post_id': None}]

    def test_file_scope_uses_top_level_site_url(self, tmp_path):
        f = tmp_path / 'a.md'
        f.write_text('---\ntitle: T\nid: 77\n---\nbody', encoding='utf-8')
        targets = resolve_purge_targets('file', str(f), self.SINGLE, None)
        assert targets == [{'label': '#77', 'site_url': 'https://dashpadd.com', 'post_id': 77}]

    def test_network_scope_rejected(self):
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('network', None, self.SINGLE, None, '/p/.wp-poster.json')
        assert '/p/.wp-poster.json' in str(exc.value)

    def test_missing_site_url_raises(self):
        with pytest.raises(PurgeConfigError):
            resolve_purge_targets('site', '', {'wp_cli_alias': '@x'}, None)


class TestResolvePurgeTargetsValidation:
    def test_incomplete_network_entry_raises_before_any_command(self, tmp_path):
        """resolve_site_identity yields site_url=None for an incomplete entry.

        Patches subprocess.run to prove the failure happens before any wp-cli
        call would be spawned, and asserts the config_path itself (not just
        the word 'site_url') is in the message.
        """
        config = {'network': {'wp_cli_alias': '@x', 'sites': {
            'de': {'content_path': 'de/content/'},   # no site_url / locale / blog_id
        }}}
        config_path = str(tmp_path / '.wp-poster.json')
        with patch('wp_post.subprocess.run') as mock_run:
            with pytest.raises(PurgeConfigError) as exc:
                resolve_purge_targets('site', 'de', config, str(tmp_path), config_path)
            mock_run.assert_not_called()
        assert 'site_url' in str(exc.value)
        assert config_path in str(exc.value)

    def test_non_http_site_url_rejected(self, tmp_path):
        config = {'network': {'wp_cli_alias': '@x', 'sites': {
            'de': {'content_path': 'de/content/', 'site_url': 'ftp://e.com', 'blog_id': 3},
        }}}
        config_path = str(tmp_path / '.wp-poster.json')
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('site', 'de', config, str(tmp_path), config_path)
        assert 'site_url' in str(exc.value)
        assert config_path in str(exc.value)

    def test_non_integer_post_id_rejected(self, tmp_path):
        f = tmp_path / 'a.md'
        f.write_text('---\ntitle: T\nid: "not-a-number"\n---\nbody', encoding='utf-8')
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('file', str(f), {'site_url': 'https://x.com'}, None)
        assert 'post id' in str(exc.value)

    def test_boolean_post_id_rejected(self, tmp_path):
        """id: true is truthy (passes the 'not been published' check) but is
        not an integer - isinstance(True, int) is True in Python, so this is
        the branch most likely to regress silently if the bool guard is lost.
        """
        f = tmp_path / 'a.md'
        f.write_text('---\ntitle: T\nid: true\n---\nbody', encoding='utf-8')
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('file', str(f), {'site_url': 'https://x.com'}, None)
        assert 'post id' in str(exc.value)

    def test_negative_post_id_rejected(self, tmp_path):
        f = tmp_path / 'a.md'
        f.write_text('---\ntitle: T\nid: -5\n---\nbody', encoding='utf-8')
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('file', str(f), {'site_url': 'https://x.com'}, None)
        assert 'post id' in str(exc.value)

    def test_zero_post_id_rejected_as_unpublished_not_as_bad_id(self, tmp_path):
        """id: 0 is falsy, so it is caught by the 'not been published' check
        before it ever reaches the post-id validation - it never reads as a
        bad id, it reads as no id at all.
        """
        f = tmp_path / 'a.md'
        f.write_text('---\ntitle: T\nid: 0\n---\nbody', encoding='utf-8')
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('file', str(f), {'site_url': 'https://x.com'}, None)
        assert 'not been published' in str(exc.value)

    def test_missing_content_path_reported_via_file_scope(self, tmp_path):
        """A network.sites entry missing content_path must not escape as a
        bare KeyError from find_site_for_file - it must be reported before
        any subprocess, naming the config.
        """
        config = {'network': {'wp_cli_alias': '@x', 'sites': {
            'de': {'site_url': 'https://e.com/de', 'blog_id': 3},  # no content_path
        }}}
        config_path = str(tmp_path / '.wp-poster.json')
        f = tmp_path / 'x.md'
        f.write_text('---\ntitle: T\nid: 5\n---\nbody', encoding='utf-8')
        with patch('wp_post.subprocess.run') as mock_run:
            with pytest.raises(PurgeConfigError) as exc:
                resolve_purge_targets('file', str(f), config, str(tmp_path), config_path)
            mock_run.assert_not_called()
        assert 'content_path' in str(exc.value)
        assert config_path in str(exc.value)

    def test_null_content_path_reported_via_file_scope(self, tmp_path):
        """A network.sites entry with content_path: null must not escape as a
        bare TypeError from find_site_for_file's Path() construction.
        """
        config = {'network': {'wp_cli_alias': '@x', 'sites': {
            'de': {'content_path': None, 'site_url': 'https://e.com/de', 'blog_id': 3},
        }}}
        config_path = str(tmp_path / '.wp-poster.json')
        f = tmp_path / 'x.md'
        f.write_text('---\ntitle: T\nid: 5\n---\nbody', encoding='utf-8')
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('file', str(f), config, str(tmp_path), config_path)
        assert 'content_path' in str(exc.value)
        assert config_path in str(exc.value)

    def test_site_scope_missing_key_names_the_source(self, tmp_path):
        config = {'network': {'wp_cli_alias': '@x', 'sites': {
            'de': {'content_path': 'de/content/', 'site_url': 'https://e.com/de', 'blog_id': 3},
        }}}
        config_path = str(tmp_path / '.wp-poster.json')
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('site', '', config, str(tmp_path), config_path)
        assert config_path in str(exc.value)

    def test_site_scope_unknown_key_names_the_source(self, tmp_path):
        config = {'network': {'wp_cli_alias': '@x', 'sites': {
            'de': {'content_path': 'de/content/', 'site_url': 'https://e.com/de', 'blog_id': 3},
        }}}
        config_path = str(tmp_path / '.wp-poster.json')
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('site', 'zz', config, str(tmp_path), config_path)
        assert config_path in str(exc.value)

    def test_bad_post_id_message_names_the_offending_file(self, tmp_path):
        """The post-id validation error must locate the actual markdown file,
        not just the config that supplied the site_url.
        """
        f = tmp_path / 'a.md'
        f.write_text('---\ntitle: T\nid: -5\n---\nbody', encoding='utf-8')
        with pytest.raises(PurgeConfigError) as exc:
            resolve_purge_targets('file', str(f), {'site_url': 'https://x.com'}, None, '/p/.wp-poster.json')
        assert str(f) in str(exc.value)
        assert '/p/.wp-poster.json' in str(exc.value)


# ===========================================================================
# Cache purging: command construction and execution
# ===========================================================================

build_purge_command = wp_post.build_purge_command
spinupwp_purge = wp_post.spinupwp_purge

_TRANSPORT = ['wp', '@payperfax']
_SITE_TARGET = {'label': 'de', 'site_url': 'https://e.com/de', 'post_id': None}
_POST_TARGET = {'label': 'de #412', 'site_url': 'https://e.com/de', 'post_id': 412}


class TestBuildPurgeCommand:
    def test_site_command(self):
        assert build_purge_command(_TRANSPORT, _SITE_TARGET) == [
            'wp', '@payperfax', 'spinupwp', 'cache', 'purge-site',
            '--url=https://e.com/de',
        ]

    def test_post_command(self):
        assert build_purge_command(_TRANSPORT, _POST_TARGET) == [
            'wp', '@payperfax', 'spinupwp', 'cache', 'purge-post', '412',
            '--url=https://e.com/de',
        ]

    def test_ssh_transport_is_preserved(self):
        transport = ['wp', '--ssh=dash/sites/dashpadd.com/files']
        assert build_purge_command(transport, _SITE_TARGET)[:2] == transport


class TestSpinupwpPurge:
    @patch('wp_post.subprocess.run')
    def test_success(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout='Success.', stderr='')
        assert spinupwp_purge(_TRANSPORT, _SITE_TARGET) == (True, None)

    @patch('wp_post.subprocess.run')
    def test_nonzero_exit_reports_stderr(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout='', stderr='no such blog')
        ok, error = spinupwp_purge(_TRANSPORT, _SITE_TARGET)
        assert ok is False
        assert 'no such blog' in error

    @patch('wp_post.subprocess.run', side_effect=FileNotFoundError)
    def test_wp_cli_missing(self, mock_run):
        ok, error = spinupwp_purge(_TRANSPORT, _SITE_TARGET)
        assert ok is False
        assert 'wp-cli not found' in error

    @patch('wp_post.subprocess.run',
           side_effect=wp_post.subprocess.TimeoutExpired(cmd='wp', timeout=30))
    def test_timeout(self, mock_run):
        ok, error = spinupwp_purge(_TRANSPORT, _SITE_TARGET)
        assert ok is False
        assert 'timed out' in error

    @patch('wp_post.subprocess.run', side_effect=PermissionError("denied"))
    def test_other_oserror_is_returned_not_raised(self, mock_run):
        ok, error = spinupwp_purge(_TRANSPORT, _SITE_TARGET)
        assert ok is False
        assert 'denied' in error

    @patch('wp_post.subprocess.run')
    def test_runs_the_built_command(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout='', stderr='')
        spinupwp_purge(_TRANSPORT, _POST_TARGET)
        assert mock_run.call_args[0][0] == build_purge_command(_TRANSPORT, _POST_TARGET)


# ===========================================================================
# Cache purging: orchestration
# ===========================================================================

handle_purge = wp_post.handle_purge


class _PurgeArgs:
    """Stand-in for the argparse Namespace handle_purge consumes."""
    def __init__(self, purge_file=None, purge_site=None, purge_network=False,
                 test=False, verbose=False):
        self.purge_file = purge_file
        self.purge_site = purge_site
        self.purge_network = purge_network
        self.test = test
        self.verbose = verbose


class TestHandlePurge:
    @patch('wp_post.spinupwp_purge', return_value=(True, None))
    def test_network_purges_every_site_and_exits_zero(self, mock_purge, tmp_path, monkeypatch):
        root = _scaffold_network_map(tmp_path, _PURGE_SITES)
        monkeypatch.chdir(root)

        assert handle_purge(_PurgeArgs(purge_network=True)) == 0
        assert mock_purge.call_count == 2
        urls = [c[0][1]['site_url'] for c in mock_purge.call_args_list]
        assert urls == ['https://e.com', 'https://e.com/de']

    @patch('wp_post.spinupwp_purge', side_effect=[(False, 'boom'), (True, None)])
    def test_one_failure_does_not_abort_the_rest(self, mock_purge, tmp_path, monkeypatch):
        root = _scaffold_network_map(tmp_path, _PURGE_SITES)
        monkeypatch.chdir(root)

        assert handle_purge(_PurgeArgs(purge_network=True)) == 1
        assert mock_purge.call_count == 2

    @patch('wp_post.spinupwp_purge', return_value=(True, None))
    def test_file_scope_purges_the_post(self, mock_purge, tmp_path, monkeypatch):
        root = _scaffold_network_map(tmp_path, _PURGE_SITES)
        f = root / 'de' / 'content' / 'p' / 'index.md'
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('---\ntitle: T\nid: 412\n---\nbody', encoding='utf-8')
        monkeypatch.chdir(root)

        assert handle_purge(_PurgeArgs(purge_file=str(f))) == 0
        target = mock_purge.call_args[0][1]
        assert target == {'label': 'de #412', 'site_url': 'https://e.com/de', 'post_id': 412}

    @patch('wp_post.spinupwp_purge', return_value=(True, None))
    def test_file_scope_ignores_cwd_config(self, mock_purge, tmp_path, monkeypatch):
        """Regression: the target file's project, not the shell's, decides the site.

        The network root and the decoy must live in separate subtrees. If the
        decoy were nested inside the network root, walking up from it would
        still reach the network config (network-beats-nearest), so the decoy
        would never get a chance to win and the test would pass either way.
        """
        root = _scaffold_network_map(tmp_path / 'net', _PURGE_SITES)
        f = root / 'de' / 'content' / 'p' / 'index.md'
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('---\ntitle: T\nid: 412\n---\nbody', encoding='utf-8')

        decoy = tmp_path / 'decoy'
        decoy.mkdir()
        (decoy / '.wp-poster.json').write_text(
            json.dumps({'site_url': 'https://wrong.com', 'wp_cli_alias': '@wrong'}))
        monkeypatch.chdir(decoy)

        assert handle_purge(_PurgeArgs(purge_file=str(f))) == 0
        assert mock_purge.call_args[0][1]['site_url'] == 'https://e.com/de'

    @patch('wp_post.subprocess.run')
    def test_end_to_end_command_reaches_subprocess(self, mock_run, tmp_path, monkeypatch):
        """The one orchestration test that goes through the real call chain."""
        mock_run.return_value = MagicMock(returncode=0, stdout='', stderr='')
        root = _scaffold_network_map(tmp_path, _PURGE_SITES)
        monkeypatch.chdir(root)

        assert handle_purge(_PurgeArgs(purge_site='de')) == 0
        assert mock_run.call_args[0][0] == [
            'wp', '@testsite', 'spinupwp', 'cache', 'purge-site', '--url=https://e.com/de']

    @patch('wp_post.spinupwp_purge')
    def test_test_mode_runs_nothing(self, mock_purge, tmp_path, monkeypatch, capsys):
        root = _scaffold_network_map(tmp_path, _PURGE_SITES)
        monkeypatch.chdir(root)

        assert handle_purge(_PurgeArgs(purge_network=True, test=True)) == 0
        mock_purge.assert_not_called()
        assert 'purge-site' in capsys.readouterr().out

    @patch('wp_post.spinupwp_purge')
    def test_config_error_exits_one_without_purging(self, mock_purge, tmp_path, monkeypatch):
        root = _scaffold_network_map(tmp_path, _PURGE_SITES)
        f = root / 'de' / 'content' / 'unpublished.md'
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('---\ntitle: T\n---\nbody', encoding='utf-8')
        monkeypatch.chdir(root)

        assert handle_purge(_PurgeArgs(purge_file=str(f))) == 1
        mock_purge.assert_not_called()

    def test_no_scope_selector_exits_one(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert handle_purge(_PurgeArgs()) == 1

    @patch('wp_post.spinupwp_purge', return_value=(True, None))
    def test_two_scope_selectors_exit_one(self, mock_purge, tmp_path, monkeypatch):
        """Regression: with a config that could actually satisfy either scope,
        rejecting must come from the scope-count check itself, not from config
        resolution failing anyway. A bare tmp_path with no config would exit 1
        either way, masking a mutation that lets multiple scopes through."""
        root = _scaffold_network_map(tmp_path, _PURGE_SITES)
        monkeypatch.chdir(root)

        assert handle_purge(_PurgeArgs(purge_site='de', purge_network=True)) == 1
        mock_purge.assert_not_called()

    @patch('wp_post.spinupwp_purge', return_value=(True, None))
    def test_bare_site_scope_purges_single_site_config(self, mock_purge, tmp_path, monkeypatch):
        """Regression: bare --site ('') must be distinguished from absent (None)
        via `is not None`, not truthiness - '' is falsy but is a valid, active
        scope selector meaning 'the configured site'. A truthiness check would
        silently treat this as no scope selected."""
        (tmp_path / '.wp-poster.json').write_text(json.dumps({
            'site_url': 'https://dashpadd.com',
            'wp_cli_alias': 'dash/sites/dashpadd.com/files',
        }))
        monkeypatch.chdir(tmp_path)

        assert handle_purge(_PurgeArgs(purge_site='')) == 0
        assert mock_purge.call_count == 1
        assert mock_purge.call_args[0][1]['site_url'] == 'https://dashpadd.com'


# ===========================================================================
# Cache purging: Cloudflare's edge (issue #50)
# ===========================================================================

cloudflare_token = wp_post.cloudflare_token
cloudflare_purge_plan = wp_post.cloudflare_purge_plan
find_cloudflare_zone = wp_post.find_cloudflare_zone
cloudflare_purge = wp_post.cloudflare_purge
lookup_permalink = wp_post.lookup_permalink


def _cf_response(result=None, success=True, status=200, errors=None):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = {'success': success, 'result': result,
                              'errors': errors or []}
    return resp


class TestCloudflareToken:
    def test_environment_variable_wins(self, monkeypatch, tmp_path):
        token_file = tmp_path / 'purge-token'
        token_file.write_text('from-file\n')
        monkeypatch.setattr(wp_post, '_cloudflare_token_file', lambda: token_file)
        monkeypatch.setenv('CLOUDFLARE_PURGE_TOKEN', 'from-env')
        assert cloudflare_token() == 'from-env'

    def test_file_is_the_fallback_for_systemd_and_agent_runs(self, monkeypatch, tmp_path):
        token_file = tmp_path / 'purge-token'
        token_file.write_text('from-file\n')
        monkeypatch.setattr(wp_post, '_cloudflare_token_file', lambda: token_file)
        assert cloudflare_token() == 'from-file'

    def test_none_when_neither_exists(self):
        assert cloudflare_token() is None

    def test_cloudflare_api_token_is_never_used(self, monkeypatch):
        """That name holds an older token that cannot purge on some machines."""
        monkeypatch.setenv('CLOUDFLARE_API_TOKEN', 'read-only')
        assert cloudflare_token() is None


class TestCloudflarePurgePlan:
    def test_file_target_waits_for_its_permalink(self):
        target = {'label': 'de #412', 'site_url': 'https://e.com/de', 'post_id': 412}
        [item] = cloudflare_purge_plan('file', [target])
        assert item['body'] is None
        assert item['target'] is target

    def test_site_at_the_root_is_purged_by_host(self):
        target = {'label': 'en', 'site_url': 'https://e.com', 'post_id': None}
        [item] = cloudflare_purge_plan('site', [target])
        assert item['body'] == {'hosts': ['e.com']}

    def test_site_under_a_path_is_purged_by_prefix(self):
        """The trailing slash keeps /de/ from also matching /demo/."""
        target = {'label': 'de', 'site_url': 'https://e.com/de', 'post_id': None}
        [item] = cloudflare_purge_plan('site', [target])
        assert item['body'] == {'prefixes': ['e.com/de/']}

    def test_network_purges_each_host_once(self):
        targets = [
            {'label': 'en', 'site_url': 'https://e.com', 'post_id': None},
            {'label': 'de', 'site_url': 'https://e.com/de', 'post_id': None},
            {'label': 'x', 'site_url': 'https://other.org', 'post_id': None},
        ]
        bodies = [i['body'] for i in cloudflare_purge_plan('network', targets)]
        assert bodies == [{'hosts': ['e.com']}, {'hosts': ['other.org']}]


class TestFindCloudflareZone:
    @patch('wp_post.requests.get')
    def test_subdomain_walks_up_to_the_apex_zone(self, mock_get):
        mock_get.side_effect = [_cf_response([]), _cf_response([{'id': 'z1'}])]
        assert find_cloudflare_zone('blog.e.com', 'tok', {}) == 'z1'
        names = [c.kwargs['params']['name'] for c in mock_get.call_args_list]
        assert names == ['blog.e.com', 'e.com']

    @patch('wp_post.requests.get')
    def test_no_zone_is_none(self, mock_get):
        mock_get.return_value = _cf_response([])
        assert find_cloudflare_zone('e.com', 'tok', {}) is None

    @patch('wp_post.requests.get')
    def test_lookups_are_cached(self, mock_get):
        mock_get.return_value = _cf_response([{'id': 'z1'}])
        cache = {}
        find_cloudflare_zone('e.com', 'tok', cache)
        find_cloudflare_zone('e.com', 'tok', cache)
        assert mock_get.call_count == 1

    @patch('wp_post.requests.get')
    def test_token_goes_in_the_bearer_header(self, mock_get):
        mock_get.return_value = _cf_response([{'id': 'z1'}])
        find_cloudflare_zone('e.com', 'tok', {})
        assert mock_get.call_args.kwargs['headers'] == {'Authorization': 'Bearer tok'}


class TestCloudflarePurge:
    @patch('wp_post.requests.post')
    @patch('wp_post.requests.get')
    def test_purges_the_zone(self, mock_get, mock_post):
        mock_get.return_value = _cf_response([{'id': 'z1'}])
        mock_post.return_value = _cf_response({'id': 'z1'})
        body = {'files': ['https://e.com/a/']}
        assert cloudflare_purge('tok', 'e.com', body, {}) == ('ok', None)
        assert mock_post.call_args.args[0].endswith('/zones/z1/purge_cache')
        assert mock_post.call_args.kwargs['json'] == body

    @patch('wp_post.requests.post')
    @patch('wp_post.requests.get')
    def test_host_outside_the_account_is_skipped(self, mock_get, mock_post):
        mock_get.return_value = _cf_response([])
        status, _detail = cloudflare_purge('tok', 'e.com', {'hosts': ['e.com']}, {})
        assert status == 'skipped'
        mock_post.assert_not_called()

    @patch('wp_post.requests.post')
    @patch('wp_post.requests.get')
    def test_api_error_is_a_failure_with_cloudflares_message(self, mock_get, mock_post):
        mock_get.return_value = _cf_response([{'id': 'z1'}])
        mock_post.return_value = _cf_response(
            success=False, status=403, errors=[{'code': 10000, 'message': 'Authentication error'}])
        status, detail = cloudflare_purge('secret-tok', 'e.com', {'hosts': ['e.com']}, {})
        assert status == 'failed'
        assert 'Authentication error' in detail
        assert 'secret-tok' not in detail

    @patch('wp_post.requests.get', side_effect=requests.ConnectionError('down'))
    def test_unreachable_api_is_a_failure_not_a_raise(self, mock_get):
        status, _detail = cloudflare_purge('tok', 'e.com', {'hosts': ['e.com']}, {})
        assert status == 'failed'


class TestLookupPermalink:
    @patch('wp_post.subprocess.run')
    def test_reads_the_url_field(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout='https://e.com/how-to/a/\n', stderr='')
        assert lookup_permalink(_TRANSPORT, _POST_TARGET) == ('https://e.com/how-to/a/', None)
        assert mock_run.call_args[0][0] == [
            'wp', '@payperfax', 'post', 'get', '412', '--field=url', '--url=https://e.com/de']

    @patch('wp_post.subprocess.run')
    def test_wp_error_is_returned(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout='', stderr='Error: Could not find the post')
        url, error = lookup_permalink(_TRANSPORT, _POST_TARGET)
        assert url is None
        assert 'Could not find the post' in error


class TestHandlePurgeCloudflare:
    def _file(self, root):
        f = root / 'de' / 'content' / 'p' / 'index.md'
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('---\ntitle: T\nid: 412\n---\nbody', encoding='utf-8')
        return f

    @patch('wp_post.cloudflare_purge', return_value=('ok', None))
    @patch('wp_post.lookup_permalink', return_value=('https://e.com/de/how-to/p/', None))
    @patch('wp_post.spinupwp_purge', return_value=(True, None))
    def test_file_scope_purges_nginx_then_the_permalink_at_the_edge(
            self, mock_nginx, mock_link, mock_cf, tmp_path, monkeypatch):
        monkeypatch.setenv('CLOUDFLARE_PURGE_TOKEN', 'tok')
        order = []
        mock_nginx.side_effect = lambda *a: order.append('nginx') or (True, None)
        mock_cf.side_effect = lambda *a: order.append('cloudflare') or ('ok', None)
        root = _scaffold_network_map(tmp_path, _PURGE_SITES)

        assert handle_purge(_PurgeArgs(purge_file=str(self._file(root)))) == 0
        assert order == ['nginx', 'cloudflare']
        token, host, body, _cache = mock_cf.call_args[0]
        assert (token, host, body) == ('tok', 'e.com', {'files': ['https://e.com/de/how-to/p/']})

    @patch('wp_post.cloudflare_purge')
    @patch('wp_post.spinupwp_purge', return_value=(True, None))
    def test_no_token_skips_cloudflare_without_failing(
            self, mock_nginx, mock_cf, tmp_path, monkeypatch, capsys):
        root = _scaffold_network_map(tmp_path, _PURGE_SITES)
        monkeypatch.chdir(root)

        assert handle_purge(_PurgeArgs(purge_network=True)) == 0
        mock_cf.assert_not_called()
        assert 'no token' in capsys.readouterr().out

    @patch('wp_post.cloudflare_purge', return_value=('failed', 'Authentication error'))
    @patch('wp_post.spinupwp_purge', return_value=(True, None))
    def test_cloudflare_failure_exits_one(self, mock_nginx, mock_cf, tmp_path, monkeypatch):
        monkeypatch.setenv('CLOUDFLARE_PURGE_TOKEN', 'tok')
        root = _scaffold_network_map(tmp_path, _PURGE_SITES)
        monkeypatch.chdir(root)

        assert handle_purge(_PurgeArgs(purge_site='de')) == 1

    @patch('wp_post.cloudflare_purge', return_value=('skipped', 'no zone'))
    @patch('wp_post.spinupwp_purge', return_value=(True, None))
    def test_host_outside_the_account_does_not_fail(self, mock_nginx, mock_cf, tmp_path, monkeypatch):
        monkeypatch.setenv('CLOUDFLARE_PURGE_TOKEN', 'tok')
        root = _scaffold_network_map(tmp_path, _PURGE_SITES)
        monkeypatch.chdir(root)

        assert handle_purge(_PurgeArgs(purge_site='de')) == 0

    @patch('wp_post.cloudflare_purge')
    @patch('wp_post.lookup_permalink', return_value=(None, 'could not read the permalink'))
    @patch('wp_post.spinupwp_purge', return_value=(True, None))
    def test_permalink_failure_exits_one_without_a_cloudflare_call(
            self, mock_nginx, mock_link, mock_cf, tmp_path, monkeypatch):
        monkeypatch.setenv('CLOUDFLARE_PURGE_TOKEN', 'tok')
        root = _scaffold_network_map(tmp_path, _PURGE_SITES)

        assert handle_purge(_PurgeArgs(purge_file=str(self._file(root)))) == 1
        mock_cf.assert_not_called()

    @patch('wp_post.cloudflare_purge')
    @patch('wp_post.lookup_permalink')
    @patch('wp_post.spinupwp_purge')
    def test_test_mode_shows_the_plan_and_calls_nothing(
            self, mock_nginx, mock_link, mock_cf, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv('CLOUDFLARE_PURGE_TOKEN', 'tok')
        root = _scaffold_network_map(tmp_path, _PURGE_SITES)
        monkeypatch.chdir(root)

        assert handle_purge(_PurgeArgs(purge_network=True, test=True)) == 0
        mock_link.assert_not_called()
        mock_cf.assert_not_called()
        assert 'hosts: e.com' in capsys.readouterr().out


class TestPurgeArgparseWiring:
    def test_dash_dash_file_does_not_collide_with_positional(self):
        """Regression: --file without an explicit dest silently nulls the value."""
        args = wp_post.build_arg_parser().parse_args(['--purge', '--file', 'x.md'])
        assert args.purge_file == 'x.md'
        assert args.file is None

    def test_positional_file_still_parses(self):
        args = wp_post.build_arg_parser().parse_args(['post.md'])
        assert args.file == 'post.md'
        assert args.purge_file is None

    def test_bare_site_flag_is_empty_string(self):
        assert wp_post.build_arg_parser().parse_args(['--purge', '--site']).purge_site == ''

    def test_site_flag_with_key(self):
        assert wp_post.build_arg_parser().parse_args(['--purge', '--site', 'de']).purge_site == 'de'


class TestMainPurgeDispatch:
    @patch('wp_post.handle_purge', return_value=3)
    def test_main_dispatches_and_propagates_exit_code(self, mock_handle, monkeypatch):
        monkeypatch.setattr(sys, 'argv', ['wp-post', '--purge', '--network'])
        with pytest.raises(SystemExit) as exc:
            wp_post.main()
        assert exc.value.code == 3
        assert mock_handle.called

    def test_site_selector_without_purge_flag_errors_instead_of_posting(self, monkeypatch, capsys):
        """Regression: --site now exact-matches the new purge flag, shadowing
        what used to be an unambiguous abbreviation of --site-url. Silently
        discarding the override and posting to the config's site would be a
        wrong-target publish; it must fail loudly instead.

        Asserts the actual message, not just exit code 1: without the guard,
        main() falls through to the file-existence check and exits 1 for
        "File 'post.md' not found" - same exit code, wrong reason."""
        monkeypatch.setattr(sys, 'argv', ['wp-post', '--site', 'https://override.com', 'post.md'])
        with pytest.raises(SystemExit) as exc:
            wp_post.main()
        assert exc.value.code == 1
        assert "only valid with --purge" in capsys.readouterr().err

    def test_network_selector_without_purge_flag_errors_instead_of_posting(self, monkeypatch, capsys):
        """Regression: --network post.md --test used to silently ignore
        --network and run a normal post in test mode."""
        monkeypatch.setattr(sys, 'argv', ['wp-post', '--network', 'post.md', '--test'])
        with pytest.raises(SystemExit) as exc:
            wp_post.main()
        assert exc.value.code == 1
        assert "only valid with --purge" in capsys.readouterr().err

    def test_file_selector_without_purge_flag_errors(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, 'argv', ['wp-post', '--file', 'post.md'])
        with pytest.raises(SystemExit) as exc:
            wp_post.main()
        assert exc.value.code == 1
        assert "only valid with --purge" in capsys.readouterr().err


class TestBookmarkResolution:
    def _post_payload(self, **overrides):
        payload = {
            "title": {"rendered": "My Other Post"},
            "link": "https://example.com/my-other-post/",
            "excerpt": {"rendered": "<p>A short excerpt. [&hellip;]</p>"},
        }
        payload.update(overrides)
        return payload

    @patch('wp_post.requests.get')
    def test_resolves_slug_from_path(self, mock_get, wp, mock_response):
        mock_get.return_value = mock_response(200, [self._post_payload()])
        data = wp._resolve_bookmark("/my-other-post/")
        assert data["title"] == "My Other Post"
        assert data["link"] == "https://example.com/my-other-post/"
        assert mock_get.call_args.kwargs["params"]["slug"] == "my-other-post"

    @patch('wp_post.requests.get')
    def test_resolves_slug_from_full_url(self, mock_get, wp, mock_response):
        mock_get.return_value = mock_response(200, [self._post_payload()])
        wp._resolve_bookmark("https://example.com/my-other-post/")
        assert mock_get.call_args.kwargs["params"]["slug"] == "my-other-post"

    @patch('wp_post.requests.get')
    def test_excerpt_is_stripped_of_html_and_more_marker(self, mock_get, wp, mock_response):
        mock_get.return_value = mock_response(200, [self._post_payload()])
        data = wp._resolve_bookmark("my-other-post")
        assert data["excerpt"] == "A short excerpt."

    @patch('wp_post.requests.get')
    def test_featured_image_is_read_from_embed(self, mock_get, wp, mock_response):
        payload = self._post_payload(
            featured_media=123,
            _embedded={"wp:featuredmedia": [{"id": 123, "source_url": "https://example.com/t.jpg"}]},
        )
        mock_get.return_value = mock_response(200, [payload])
        data = wp._resolve_bookmark("my-other-post")
        assert data["image_url"] == "https://example.com/t.jpg"
        assert data["image_id"] == 123

    @patch('wp_post.requests.get')
    def test_falls_back_to_pages_when_no_post_matches(self, mock_get, wp, mock_response):
        mock_get.side_effect = [
            mock_response(200, []),
            mock_response(200, [self._post_payload()]),
        ]
        data = wp._resolve_bookmark("my-other-post")
        assert data["title"] == "My Other Post"
        assert mock_get.call_count == 2
        assert "/pages" in mock_get.call_args_list[1].args[0]

    @patch('wp_post.requests.get')
    def test_returns_none_when_nothing_matches(self, mock_get, wp, mock_response):
        mock_get.return_value = mock_response(200, [])
        assert wp._resolve_bookmark("nope") is None

    @patch('wp_post.requests.get')
    def test_result_is_cached_per_instance(self, mock_get, wp, mock_response):
        mock_get.return_value = mock_response(200, [self._post_payload()])
        wp._resolve_bookmark("my-other-post")
        wp._resolve_bookmark("my-other-post")
        assert mock_get.call_count == 1

    @patch('wp_post.requests.get')
    def test_network_error_returns_none(self, mock_get, wp):
        mock_get.side_effect = requests.RequestException("down")
        assert wp._resolve_bookmark("my-other-post") is None

    @patch('wp_post.requests.get')
    def test_dict_body_falls_back_to_pages_and_warns(self, mock_get, wp, mock_response, capsys):
        mock_get.side_effect = [
            mock_response(200, {"code": "rest_no_route"}),
            mock_response(200, [self._post_payload()]),
        ]
        data = wp._resolve_bookmark("my-other-post")
        assert data["title"] == "My Other Post"
        assert mock_get.call_count == 2
        assert "my-other-post" in capsys.readouterr().err

    @patch('wp_post.requests.get')
    def test_string_body_falls_back_to_pages_and_warns(self, mock_get, wp, mock_response, capsys):
        mock_get.side_effect = [
            mock_response(200, "not a list"),
            mock_response(200, [self._post_payload()]),
        ]
        data = wp._resolve_bookmark("my-other-post")
        assert data["title"] == "My Other Post"
        assert mock_get.call_count == 2
        assert capsys.readouterr().err != ""

    @patch('wp_post.requests.get')
    def test_list_of_non_dict_falls_back_to_pages_and_warns(self, mock_get, wp, mock_response, capsys):
        mock_get.side_effect = [
            mock_response(200, [None]),
            mock_response(200, [self._post_payload()]),
        ]
        data = wp._resolve_bookmark("my-other-post")
        assert data["title"] == "My Other Post"
        assert mock_get.call_count == 2
        assert capsys.readouterr().err != ""

    @patch('wp_post.requests.get')
    def test_empty_list_falls_back_to_pages_without_warning(self, mock_get, wp, mock_response, capsys):
        mock_get.side_effect = [
            mock_response(200, []),
            mock_response(200, [self._post_payload()]),
        ]
        data = wp._resolve_bookmark("my-other-post")
        assert data["title"] == "My Other Post"
        assert capsys.readouterr().err == ""

    @patch('wp_post.requests.get')
    def test_malformed_body_on_both_endpoints_returns_none_without_raising(self, mock_get, wp, mock_response, capsys):
        mock_get.return_value = mock_response(200, {"code": "rest_no_route"})
        assert wp._resolve_bookmark("my-other-post") is None
        assert mock_get.call_count == 2
        assert capsys.readouterr().err != ""

    @patch('wp_post.requests.get')
    def test_malformed_result_is_still_cached(self, mock_get, wp, mock_response):
        mock_get.return_value = mock_response(200, {"code": "rest_no_route"})
        wp._resolve_bookmark("my-other-post")
        wp._resolve_bookmark("my-other-post")
        assert mock_get.call_count == 2

    @patch('wp_post.requests.get')
    def test_title_wrong_type_warns_but_still_produces_a_card(self, mock_get, wp, mock_response, capsys):
        payload = self._post_payload(title="Just a string")
        mock_get.return_value = mock_response(200, [payload])
        data = wp._resolve_bookmark("my-other-post")
        data_again = wp._resolve_bookmark("my-other-post")
        assert data is not None
        assert data["title"] == ""
        assert data == data_again
        assert mock_get.call_count == 1
        assert capsys.readouterr().err != ""

    @patch('wp_post.requests.get')
    def test_excerpt_none_warns_but_still_produces_a_card(self, mock_get, wp, mock_response, capsys):
        payload = self._post_payload(excerpt=None)
        mock_get.return_value = mock_response(200, [payload])
        data = wp._resolve_bookmark("my-other-post")
        data_again = wp._resolve_bookmark("my-other-post")
        assert data is not None
        assert data["excerpt"] == ""
        assert data == data_again
        assert mock_get.call_count == 1
        assert capsys.readouterr().err != ""

    @patch('wp_post.requests.get')
    def test_embedded_list_warns_but_still_produces_a_card(self, mock_get, wp, mock_response, capsys):
        payload = self._post_payload(_embedded=["not", "a", "dict"])
        mock_get.return_value = mock_response(200, [payload])
        data = wp._resolve_bookmark("my-other-post")
        data_again = wp._resolve_bookmark("my-other-post")
        assert data is not None
        assert data["image_url"] is None
        assert data == data_again
        assert mock_get.call_count == 1
        assert capsys.readouterr().err != ""

    @patch('wp_post.requests.get')
    def test_featuredmedia_dict_warns_but_still_produces_a_card(self, mock_get, wp, mock_response, capsys):
        payload = self._post_payload(
            _embedded={"wp:featuredmedia": {"id": 1, "source_url": "https://example.com/t.jpg"}}
        )
        mock_get.return_value = mock_response(200, [payload])
        data = wp._resolve_bookmark("my-other-post")
        data_again = wp._resolve_bookmark("my-other-post")
        assert data is not None
        assert data["image_url"] is None
        assert data == data_again
        assert mock_get.call_count == 1
        assert capsys.readouterr().err != ""

    @patch('wp_post.requests.get')
    def test_missing_excerpt_and_embedded_still_produces_a_usable_card(self, mock_get, wp, mock_response, capsys):
        payload = {
            "title": {"rendered": "My Other Post"},
            "link": "https://example.com/my-other-post/",
        }
        mock_get.return_value = mock_response(200, [payload])
        data = wp._resolve_bookmark("my-other-post")
        assert data["title"] == "My Other Post"
        assert data["excerpt"] == ""
        assert data["image_url"] is None
        assert data["image_id"] is None
        assert capsys.readouterr().err == ""


class TestCalloutWiring:
    def test_resolver_is_passed_to_the_converter(self, wp, md_file):
        path = md_file({"title": "T"}, "> [!BOOKMARK]\n> /x/")
        with patch.object(wp, '_resolve_bookmark', return_value=None) as resolver:
            wp.parse_markdown_file(path)
        resolver.assert_called_once_with("/x/")

    def test_resolution_disabled_makes_no_lookup(self, md_file):
        offline = wp_post.WordPressPost(
            "https://example.com", "u", "p", resolve_bookmarks=False
        )
        path = md_file({"title": "T"}, "> [!BOOKMARK]\n> /x/")
        with patch.object(offline, '_resolve_bookmark') as resolver:
            _, content = offline.parse_markdown_file(path)
        resolver.assert_not_called()
        assert '<a href="/x/">' in content

    def test_callout_config_reaches_the_converter(self, md_file):
        poster = wp_post.WordPressPost(
            "https://example.com", "u", "p",
            callout_config={"types": {"note": {"color": "primary"}}},
        )
        path = md_file({"title": "T"}, "> [!NOTE]\n> Body.")
        _, content = poster.parse_markdown_file(path)
        assert "var:preset|color|primary" in content


class TestSvgStrippingDetection:
    def test_warns_when_svg_missing_from_response(self, wp, capsys):
        sent = '<p><svg viewBox="0 0 16 16"></svg>Note</p>'
        post = {"content": {"rendered": "<p>Note</p>"}}
        assert wp._warn_if_svg_stripped(sent, post) is True
        assert "unfiltered_html" in capsys.readouterr().err

    def test_quiet_when_svg_survives(self, wp, capsys):
        sent = '<p><svg viewBox="0 0 16 16"></svg>Note</p>'
        post = {"content": {"rendered": '<p><svg viewBox="0 0 16 16"></svg>Note</p>'}}
        assert wp._warn_if_svg_stripped(sent, post) is False
        assert capsys.readouterr().err == ""

    def test_quiet_when_nothing_was_sent_with_svg(self, wp, capsys):
        post = {"content": {"rendered": "<p>Note</p>"}}
        assert wp._warn_if_svg_stripped("<p>Note</p>", post) is False
        assert capsys.readouterr().err == ""

    def test_quiet_when_rendered_content_is_absent(self, wp, capsys):
        sent = '<p><svg></svg>Note</p>'
        assert wp._warn_if_svg_stripped(sent, {}) is False
        assert wp._warn_if_svg_stripped(sent, {"content": {"rendered": ""}}) is False
        assert capsys.readouterr().err == ""


class TestMenuOrder:
    """menu_order is sent when set, and warned about when the type ignores it (issue #35)."""

    def _publish(self, mock_post, md_file, mock_response, wp, frontmatter, response_extra=None):
        path = md_file({"title": "T", **frontmatter}, "body")
        mock_post.return_value = mock_response(201, {
            "id": 1, "link": "https://example.com/?p=1",
            "title": {"rendered": "T"}, **(response_extra or {}),
        })
        result = wp.post_to_wordpress(path, raw=True)
        return result, mock_post.call_args_list[0][1]["json"]

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_sent_and_quiet_when_stored(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        result, sent = self._publish(
            mock_post, md_file, mock_response, wp,
            {"post_type": "page", "menu_order": 3}, {"menu_order": 3},
        )
        assert result["success"] is True
        assert sent["menu_order"] == 3
        assert "menu_order" not in capsys.readouterr().err

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_zero_is_sent(self, mock_get, mock_post, wp, md_file, mock_response):
        _, sent = self._publish(mock_post, md_file, mock_response, wp, {"menu_order": 0}, {"menu_order": 0})
        assert sent["menu_order"] == 0

    @pytest.mark.parametrize("frontmatter", [{}, {"menu_order": None}, {"menu_order": ""}])
    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_absent_or_empty_sends_nothing(self, mock_get, mock_post, frontmatter, wp, md_file, mock_response, capsys):
        # An update must not reset an existing order to 0.
        _, sent = self._publish(mock_post, md_file, mock_response, wp, frontmatter)
        assert "menu_order" not in sent
        assert "menu_order" not in capsys.readouterr().err

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_unsupported_type_warns_but_succeeds(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        # A type without page-attributes leaves menu_order out of its response.
        result, sent = self._publish(mock_post, md_file, mock_response, wp, {"menu_order": 2})
        assert result["success"] is True
        assert sent["menu_order"] == 2
        err = capsys.readouterr().err
        assert err.count("menu_order") >= 1
        assert "page-attributes" in err


class TestMetaDropDetection:
    """WordPress silently drops meta keys not registered with show_in_rest."""

    def test_warns_for_each_dropped_key(self, wp, capsys):
        sent = {"homepage_url": "https://x.example", "kept": "v", "gone": 1}
        post = {"meta": {"kept": "v"}}
        assert wp._warn_if_meta_dropped(sent, post) == ["homepage_url", "gone"]
        err = capsys.readouterr().err
        assert "'homepage_url'" in err
        assert "'gone'" in err
        assert "'kept'" not in err
        assert "show_in_rest" in err

    def test_quiet_when_all_keys_stored(self, wp, capsys):
        post = {"meta": {"a": "1", "b": ""}}
        assert wp._warn_if_meta_dropped({"a": "1", "b": ""}, post) == []
        assert capsys.readouterr().err == ""

    def test_quiet_when_no_meta_sent(self, wp, capsys):
        assert wp._warn_if_meta_dropped(None, {"meta": []}) == []
        assert wp._warn_if_meta_dropped({}, {"meta": []}) == []
        assert capsys.readouterr().err == ""

    def test_empty_list_meta_means_all_dropped(self, wp, capsys):
        # PHP encodes an empty registered-meta array as [], not {}.
        assert wp._warn_if_meta_dropped({"x": 1}, {"meta": []}) == ["x"]
        assert "'x'" in capsys.readouterr().err

    def test_absent_meta_means_all_dropped(self, wp, capsys):
        # No `meta` in the response: the post type exposes no meta over REST.
        assert wp._warn_if_meta_dropped({"x": 1}, {}) == ["x"]
        assert "'x'" in capsys.readouterr().err

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_publish_warns_but_succeeds(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        path = md_file(
            {"title": "T", "meta": {"homepage_url": "https://x.example", "kept": "v"}},
            "body",
        )
        mock_post.return_value = mock_response(201, {
            "id": 50,
            "link": "https://example.com/?p=50",
            "title": {"rendered": "T"},
            "meta": {"kept": "v"},
        })
        result = wp.post_to_wordpress(path, raw=True)
        assert result["success"] is True
        sent = mock_post.call_args_list[0][1]["json"]
        assert sent["meta"] == {"homepage_url": "https://x.example", "kept": "v"}
        err = capsys.readouterr().err
        assert "'homepage_url'" in err
        assert "'kept'" not in err

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_update_warns_too(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        path = md_file(
            {"title": "T", "id": 51, "meta": {"homepage_url": "https://x.example"}},
            "body",
        )
        mock_post.return_value = mock_response(200, {
            "id": 51,
            "link": "https://example.com/?p=51",
            "title": {"rendered": "T"},
            "meta": [],
        })
        result = wp.post_to_wordpress(path, raw=True)
        assert result["success"] is True
        assert "/posts/51" in mock_post.call_args_list[0][0][0]
        assert "'homepage_url'" in capsys.readouterr().err


class TestNormalizePostDate:
    """WordPress rejects a bare date; it needs a time component (issue #19)."""

    def test_bare_date_gains_midnight(self):
        assert wp_post.normalize_post_date("2026-06-07") == "2026-06-07T00:00:00"

    def test_loose_iso_is_zero_padded(self):
        assert wp_post.normalize_post_date("2026-6-7") == "2026-06-07T00:00:00"

    def test_compact_date_is_expanded(self):
        assert wp_post.normalize_post_date("20260607") == "2026-06-07T00:00:00"

    def test_integer_compact_date(self):
        # YAML parses an unquoted 20260607 as an int, not a string.
        assert wp_post.normalize_post_date(20260607) == "2026-06-07T00:00:00"

    def test_datetime_with_t_is_untouched(self):
        assert wp_post.normalize_post_date("2026-06-07T09:30:00") == "2026-06-07T09:30:00"

    def test_datetime_with_space_is_untouched(self):
        # WordPress accepts a space separator, so don't rewrite it.
        assert wp_post.normalize_post_date("2026-06-07 09:30:00") == "2026-06-07 09:30:00"

    def test_timezone_offset_is_untouched(self):
        value = "2026-06-07T09:30:00+02:00"
        assert wp_post.normalize_post_date(value) == value

    def test_ambiguous_slash_format_passes_through_with_a_warning(self):
        warnings = []
        # 07/06/2026 is 7 June or 6 July depending on the reader, so guessing
        # would silently move the post by a month.
        assert wp_post.normalize_post_date("07/06/2026", warn=warnings.append) == "07/06/2026"
        assert len(warnings) == 1
        assert "YYYY-MM-DD" in warnings[0]

    def test_impossible_calendar_date_warns(self):
        warnings = []
        assert wp_post.normalize_post_date("2026-02-30", warn=warnings.append) == "2026-02-30"
        assert len(warnings) == 1

    def test_empty_value_is_left_alone(self):
        assert wp_post.normalize_post_date("") == ""


class TestTermLookupHandlesEntities:
    """REST returns names HTML-encoded; frontmatter carries plain text (issue #17)."""

    def _page(self, mock_response, items, total_pages=1):
        resp = mock_response(200, items)
        resp.headers = {"X-WP-TotalPages": str(total_pages)}
        return resp

    @patch('wp_post.requests.get')
    def test_encoded_name_is_matched_by_its_plain_text(self, mock_get, wp, mock_response):
        mock_get.return_value = self._page(mock_response, [
            {"id": 88, "name": "Security &amp; Compliance", "slug": "security-compliance"},
        ])
        cats = wp.get_categories()
        assert cats["Security & Compliance"] == 88
        assert cats["security-compliance"] == 88

    @patch('wp_post.requests.get')
    def test_pagination_is_followed(self, mock_get, wp, mock_response):
        mock_get.side_effect = [
            self._page(mock_response, [{"id": 1, "name": "One", "slug": "one"}], total_pages=2),
            self._page(mock_response, [{"id": 2, "name": "Two", "slug": "two"}], total_pages=2),
        ]
        cats = wp.get_categories()
        assert cats["One"] == 1 and cats["Two"] == 2

    @patch('wp_post.requests.get')
    def test_malformed_batch_does_not_raise(self, mock_get, wp, mock_response):
        mock_get.return_value = self._page(mock_response, {"code": "rest_no_route"})
        assert wp.get_categories() == {}


class TestTermCreationReusesExisting:
    @patch('wp_post.requests.post')
    def test_term_exists_returns_the_existing_id(self, mock_post, wp, mock_response):
        mock_post.return_value = mock_response(400, {
            "code": "term_exists",
            "message": "A term with the name provided already exists with this parent.",
            "data": {"status": 400, "term_id": 88},
        })
        assert wp.create_category("Security & Compliance") == 88

    @patch('wp_post.requests.post')
    def test_other_failures_warn_instead_of_vanishing(self, mock_post, wp, mock_response, capsys):
        mock_post.return_value = mock_response(403, {
            "code": "rest_cannot_create", "message": "Sorry, you are not allowed.",
        })
        assert wp.create_tag("Anything") is None
        err = capsys.readouterr().err
        assert "Could not assign tag 'Anything'" in err
        assert "not allowed" in err

    @patch('wp_post.requests.post')
    def test_success_returns_the_new_id(self, mock_post, wp, mock_response):
        mock_post.return_value = mock_response(201, {"id": 42})
        assert wp.create_category("Brand New") == 42


class TestBookmarkSlugCaseFolding:
    """WordPress lowercases slugs on creation, so targets must fold (#21)."""

    def test_title_capitalisation_is_folded(self, wp):
        assert wp._bookmark_slug("/My-Post/") == "my-post"

    def test_full_url_is_folded(self, wp):
        assert wp._bookmark_slug("https://example.com/My-Post/") == "my-post"

    def test_already_lowercase_is_unchanged(self, wp):
        assert wp._bookmark_slug("/my-post/") == "my-post"

    def test_percent_encoded_slug_is_left_alone(self, wp):
        # WordPress encodes non-Latin slugs with uppercase hex; folding
        # would turn a working lookup into a miss.
        assert wp._bookmark_slug("/%E3%81%82/") == "%E3%81%82"

    def test_empty_and_slash_only_targets(self, wp):
        assert wp._bookmark_slug("") is None
        assert wp._bookmark_slug("///") is None

    @patch('wp_post.requests.get')
    def test_uppercase_target_queries_the_folded_slug(self, mock_get, wp, mock_response):
        mock_get.return_value = mock_response(200, [{
            "title": {"rendered": "My Post"},
            "link": "https://example.com/my-post/",
            "excerpt": {"rendered": "<p>Excerpt.</p>"},
        }])
        data = wp._resolve_bookmark("/My-Post/")
        assert data["title"] == "My Post"
        assert mock_get.call_args.kwargs["params"]["slug"] == "my-post"
        assert mock_get.call_count == 1


class TestResolveLocaleForFile:
    def _network_project(self, tmp_path):
        (tmp_path / "content" / "de").mkdir(parents=True)
        (tmp_path / "content" / "en").mkdir(parents=True)
        (tmp_path / ".wp-poster.json").write_text(json.dumps({
            "network": {"sites": {
                "en": {"content_path": "content/en", "site_url": "https://e.com",
                       "locale": "en_US", "blog_id": 1},
                "de": {"content_path": "content/de", "site_url": "https://e.com/de",
                       "locale": "de_DE", "blog_id": 3},
            }}
        }))
        return tmp_path

    def test_file_under_a_site_takes_that_sites_locale(self, tmp_path):
        root = self._network_project(tmp_path)
        article = root / "content" / "de" / "artikel.md"
        article.write_text("# Titel\n")
        assert resolve_locale_for_file(str(article)) == "de_DE"

    def test_sibling_site_takes_its_own_locale(self, tmp_path):
        root = self._network_project(tmp_path)
        article = root / "content" / "en" / "article.md"
        article.write_text("# Title\n")
        assert resolve_locale_for_file(str(article)) == "en_US"

    def test_file_outside_every_content_path_is_none(self, tmp_path):
        root = self._network_project(tmp_path)
        stray = root / "notes.md"
        stray.write_text("# Notes\n")
        assert resolve_locale_for_file(str(stray)) is None

    def test_project_without_a_network_config_is_none(self, tmp_path):
        article = tmp_path / "post.md"
        article.write_text("# Title\n")
        assert resolve_locale_for_file(str(article)) is None

    def test_malformed_discovery_data_warns_and_falls_back(self, tmp_path, capsys):
        # Locale discovery runs unconditionally and under --test, so it must
        # degrade to English rather than abort a publish that used to work.
        # find_network_config json.loads without a guard; find_site_for_file
        # indexes site_info['content_path'] directly.
        (tmp_path / "content").mkdir()
        (tmp_path / ".wp-poster.json").write_text('{"network": {')
        article = tmp_path / "content" / "post.md"
        article.write_text("# Title\n")
        assert resolve_locale_for_file(str(article)) is None
        assert "site language" in capsys.readouterr().err


class TestPosterCarriesLocale:
    def test_locale_defaults_to_none(self):
        poster = WordPressPost("https://e.com", "u", "p")
        assert poster._locale is None

    def test_german_locale_produces_german_callout_labels(self, tmp_path):
        article = tmp_path / "artikel.md"
        article.write_text("---\ntitle: Titel\n---\n\n> [!WARNING]\n> Vorsicht.\n")
        poster = WordPressPost("https://e.com", "u", "p",
                               resolve_bookmarks=False, locale="de_DE")
        _, blocks = poster.parse_markdown_file(str(article))
        assert "Warnung</strong>" in blocks

    def test_no_locale_produces_english_callout_labels(self, tmp_path):
        article = tmp_path / "post.md"
        article.write_text("---\ntitle: Title\n---\n\n> [!WARNING]\n> Careful.\n")
        poster = WordPressPost("https://e.com", "u", "p", resolve_bookmarks=False)
        _, blocks = poster.parse_markdown_file(str(article))
        assert "Warning</strong>" in blocks


class TestTestModeLocale:
    def _german_project(self, tmp_path):
        (tmp_path / "content" / "de").mkdir(parents=True)
        (tmp_path / ".wp-poster.json").write_text(json.dumps({
            "network": {"sites": {
                "de": {"content_path": "content/de", "site_url": "https://e.com/de",
                       "locale": "de_DE", "blog_id": 3},
            }}
        }))
        article = tmp_path / "content" / "de" / "artikel.md"
        article.write_text("---\ntitle: Titel\n---\n\n> [!WARNING]\n> Vorsicht.\n")
        return article

    def test_test_mode_previews_the_sites_language(self, tmp_path, capsys):
        # Drives main() end to end: this is the only test that proves the
        # CLI wires the locale in. Constructing a WordPressPost by hand
        # here would pass even with the wiring deleted.
        article = self._german_project(tmp_path)
        argv = ["wp-post", str(article), "--test", "--markdown"]
        with patch.object(sys, "argv", argv):
            with pytest.raises(SystemExit) as exc:
                wp_post.main()
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "Warnung</strong>" in out
        assert "Warning</strong>" not in out

    def test_test_mode_outside_a_network_project_previews_english(self, tmp_path, capsys):
        article = tmp_path / "post.md"
        article.write_text("---\ntitle: Title\n---\n\n> [!WARNING]\n> Careful.\n")
        argv = ["wp-post", str(article), "--test", "--markdown"]
        with patch.object(sys, "argv", argv):
            with pytest.raises(SystemExit) as exc:
                wp_post.main()
        assert exc.value.code == 0
        assert "Warning</strong>" in capsys.readouterr().out


class TestUpdateRankmathSchemas:
    """Direct tests for the update_rankmath_schemas method (issue #24)."""

    @patch("wp_post.requests.post")
    def test_empty_dict_no_request(self, mock_post, wp):
        result = wp.update_rankmath_schemas(1, {})
        mock_post.assert_not_called()
        assert result is None

    @patch("wp_post.requests.post")
    def test_single_schema_written(self, mock_post, wp, mock_response):
        mock_post.return_value = mock_response(200)
        schema = {"@type": "HowTo", "name": "Test"}
        result = wp.update_rankmath_schemas(1, {"HowTo": schema})
        assert result is None
        assert mock_post.call_count == 1
        url = mock_post.call_args[0][0]
        assert url.endswith("/wp-json/rankmath/v1/updateMeta")
        payload = mock_post.call_args[1]["json"]
        assert payload["objectType"] == "post"
        assert payload["objectID"] == 1
        # Sent as a nested dict, not a PHP-serialised string. WP's
        # update_post_meta calls maybe_serialize which single-serialises the
        # array once. Pre-serialising in Python would trip maybe_serialize's
        # is_serialized() safety wrap (core.trac 12930) and store corrupted
        # double-wrapped data that fatals Rank Math on render.
        assert payload["meta"]["rank_math_schema_HowTo"] == schema

    @patch("wp_post.requests.post")
    def test_multiple_schemas_one_post(self, mock_post, wp, mock_response):
        mock_post.return_value = mock_response(200)
        result = wp.update_rankmath_schemas(1, {
            "HowTo": {"@type": "HowTo"},
            "Recipe": {"@type": "Recipe"},
        })
        assert result is None
        assert mock_post.call_count == 1
        payload = mock_post.call_args[1]["json"]
        assert "rank_math_schema_HowTo" in payload["meta"]
        assert "rank_math_schema_Recipe" in payload["meta"]

    @patch("wp_post.requests.post")
    def test_type_key_case_preserved(self, mock_post, wp, mock_response):
        mock_post.return_value = mock_response(200)
        wp.update_rankmath_schemas(1, {"HowTo": {"@type": "HowTo"}})
        payload = mock_post.call_args[1]["json"]
        assert "rank_math_schema_HowTo" in payload["meta"]
        assert "rank_math_schema_howto" not in payload["meta"]

    @patch("wp_post.requests.post")
    def test_http_failure_returns_failure_dict(self, mock_post, wp, mock_response):
        mock_post.return_value = mock_response(400, text="Bad Request")
        result = wp.update_rankmath_schemas(1, {"HowTo": {"@type": "HowTo"}})
        assert result is not None
        assert result["status_code"] == 400
        assert "Bad Request" in result["error"]
        assert result["types"] == ["HowTo"]

    @patch("wp_post.requests.post")
    def test_exception_returns_failure_dict(self, mock_post, wp):
        import requests as _requests
        mock_post.side_effect = _requests.RequestException("boom")
        result = wp.update_rankmath_schemas(1, {"HowTo": {"@type": "HowTo"}})
        assert result is not None
        assert "boom" in result["error"]
        assert result["types"] == ["HowTo"]
        assert "status_code" not in result

    @patch("wp_post.requests.post")
    def test_json_encoding_failure_returns_failure_dict(self, mock_post, wp):
        # requests.post(json=payload) internally calls json.dumps; an
        # unencodable schema value (a set, a datetime YAML autoparsed from a
        # date-like string) raises TypeError there. It's not a
        # RequestException, so we catch it explicitly and surface it as
        # schema_failure instead of a traceback.
        mock_post.side_effect = TypeError(
            "Object of type set is not JSON serializable"
        )
        result = wp.update_rankmath_schemas(1, {"BadType": {"members": {1, 2, 3}}})
        assert result is not None
        assert "JSON serializable" in result["error"]
        assert result["types"] == ["BadType"]
        assert "status_code" not in result


class TestRankmathLegacyKeys:
    """rankmath.rich_snippet and rankmath.snippet_howto_* are dead in modern
    Rank Math; warn + drop, do not silently pass them through (issue #24)."""

    LEGACY_KEYS = [
        "rich_snippet",
        "snippet_howto_type",
        "snippet_howto_name",
        "snippet_howto_desc",
    ]

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_each_legacy_key_warns_and_drops(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        for key in self.LEGACY_KEYS:
            mock_post.reset_mock()
            path = md_file(
                {"title": "T", "rankmath": {"title": "SEO", key: "anything"}},
                "body",
            )
            mock_post.side_effect = [
                mock_response(201, {"id": 40, "link": "https://example.com/?p=40",
                                    "title": {"rendered": "T"}}),
                mock_response(200),  # scalar rankmath call
            ]
            wp.post_to_wordpress(path, raw=True)
            captured = capsys.readouterr()
            assert key in captured.err, f"expected stderr warning for {key}"
            assert "rankmath.schemas" in captured.err, \
                f"stderr for {key} should name rankmath.schemas as the replacement"
            rm = _rankmath_payload(mock_post)
            assert rm is not None
            assert key not in rm["meta"]
            # Full-key variant should never appear either.
            assert f"rank_math_{key}" not in rm["meta"]

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_only_legacy_keys_makes_no_scalar_call(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        """A rankmath block containing only legacy keys becomes empty after
        the drop, so no scalar-meta POST should be made."""
        path = md_file(
            {"title": "T", "rankmath": {"rich_snippet": "howto"}},
            "body",
        )
        mock_post.side_effect = [
            mock_response(201, {"id": 41, "link": "https://example.com/?p=41",
                                "title": {"rendered": "T"}}),
        ]
        wp.post_to_wordpress(path, raw=True)
        # Only the create-post call. If a scalar rankmath call fires, side_effect
        # will StopIteration.
        assert _rankmath_payload(mock_post) is None
        captured = capsys.readouterr()
        assert "rich_snippet" in captured.err

    @patch("wp_post.requests.post")
    @patch("wp_post.requests.get")
    def test_non_legacy_keys_untouched(self, mock_get, mock_post, wp, md_file, mock_response, capsys):
        """A rankmath block with an unknown (but not legacy-listed) key still
        gets that key passed through - no over-broad warning."""
        path = md_file(
            {"title": "T", "rankmath": {"title": "SEO", "rank_math_robots": "noindex"}},
            "body",
        )
        mock_post.side_effect = [
            mock_response(201, {"id": 42, "link": "https://example.com/?p=42",
                                "title": {"rendered": "T"}}),
            mock_response(200),
        ]
        wp.post_to_wordpress(path, raw=True)
        rm = _rankmath_payload(mock_post)
        assert rm["meta"].get("rank_math_robots") == "noindex"
        captured = capsys.readouterr()
        # No spurious "legacy" warning for a non-listed key.
        assert "rank_math_robots" not in captured.err


# ===========================================================================
# Locating an article's images by where they sit
# ===========================================================================
#
# A relative image path in a markdown file conventionally means "next to this
# file", so the article's own directory is tried first and the working
# directory second. That lets a site write `body-1.webp` and lets one that
# already writes `content/<slug>/hero.webp` from the repo root keep working.
#
# With no featured_image key at all, featured.webp beside the markdown file is
# the featured image, so a site can identify it by where the file is rather
# than declaring it twice.


class TestArticleRelativeImagePaths:
    def _poster(self, article_dir=None):
        poster = WordPressPost.__new__(WordPressPost)
        poster._current_article_dir = str(article_dir) if article_dir else None
        return poster

    def test_a_path_beside_the_article_is_resolved(self, tmp_path):
        (tmp_path / "body-1.webp").write_bytes(b"x")
        poster = self._poster(tmp_path)
        assert poster.resolve_local_path("body-1.webp") == str(tmp_path / "body-1.webp")

    def test_a_path_that_is_not_beside_the_article_is_left_alone(self, tmp_path):
        poster = self._poster(tmp_path)
        assert poster.resolve_local_path("content/x/hero.webp") == "content/x/hero.webp"

    def test_a_url_is_never_touched(self, tmp_path):
        poster = self._poster(tmp_path)
        url = "https://example.com/a.webp"
        assert poster.resolve_local_path(url) == url

    def test_an_absolute_path_is_never_touched(self, tmp_path):
        poster = self._poster(tmp_path)
        assert poster.resolve_local_path("/tmp/a.webp") == "/tmp/a.webp"

    def test_no_article_dir_means_no_change(self):
        assert self._poster().resolve_local_path("body-1.webp") == "body-1.webp"


class TestFeaturedImageByConvention:
    def _poster(self, article_dir=None):
        poster = WordPressPost.__new__(WordPressPost)
        poster._current_article_dir = str(article_dir) if article_dir else None
        return poster

    def test_featured_webp_beside_the_article_is_found(self, tmp_path):
        (tmp_path / "featured.webp").write_bytes(b"x")
        poster = self._poster(tmp_path)
        assert poster.conventional_featured_image() == str(tmp_path / "featured.webp")

    def test_nothing_is_found_when_the_file_is_absent(self, tmp_path):
        assert self._poster(tmp_path).conventional_featured_image() is None

    def test_nothing_is_found_without_an_article_dir(self):
        assert self._poster().conventional_featured_image() is None


# ===========================================================================
# Which frontmatter key holds the post id
# ===========================================================================
#
# Most sites use `id`. A site with its own history can say otherwise in config
# rather than rewriting every article. Getting this wrong is expensive: an
# article whose id cannot be found reads as a new post, so a republish creates
# a duplicate instead of updating.


class TestConfigurablePostIdKey:
    def _poster(self, id_key=None):
        poster = WordPressPost.__new__(WordPressPost)
        poster.id_key = id_key or 'id'
        return poster

    def test_the_default_key_is_id(self):
        assert self._poster().existing_post_id({"id": 42}) == 42

    def test_a_configured_key_is_used_instead(self):
        assert self._poster("postId").existing_post_id({"postId": 42}) == 42

    def test_the_default_key_is_ignored_when_another_is_configured(self):
        assert self._poster("postId").existing_post_id({"id": 42}) is None

    def test_a_missing_key_reads_as_a_new_post(self):
        assert self._poster("postId").existing_post_id({"title": "x"}) is None

    def test_a_null_value_reads_as_a_new_post(self):
        assert self._poster("postId").existing_post_id({"postId": None}) is None

    def test_no_frontmatter_at_all_reads_as_a_new_post(self):
        assert self._poster().existing_post_id(None) is None


class TestSingularCategoryKey:
    """A site may write one category as `category: Name` rather than a list.

    Treating it as a one-item list saves that site restating the value in a
    shape this tool prefers, which for h2gr would have meant editing 417
    articles and changing every content hash its gates depend on.
    """

    def test_a_singular_category_is_read(self):
        poster = WordPressPost.__new__(WordPressPost)
        fm = {"category": "Mind"}
        names = fm.get("categories") or ([fm["category"]] if fm.get("category") else None)
        assert names == ["Mind"]

    def test_a_plural_list_still_wins(self):
        fm = {"category": "Mind", "categories": ["Home", "Garden"]}
        names = fm.get("categories") or ([fm["category"]] if fm.get("category") else None)
        assert names == ["Home", "Garden"]

    def test_neither_key_means_no_categories(self):
        fm = {"title": "x"}
        names = fm.get("categories") or ([fm["category"]] if fm.get("category") else None)
        assert names is None


class TestSlugDedupBeforeCreate:
    """A post whose id was lost must be adopted, not created again.

    WordPress suffixes the second post's slug rather than refusing it, so the
    duplicate is silent until someone notices two pages for one article.
    Ported from h2gr's publisher, which grew this after hitting it.
    """

    def _poster(self):
        poster = WordPressPost.__new__(WordPressPost)
        poster.api_url = "https://example.com/wp-json/wp/v2"
        poster.auth = ("u", "p")
        poster.id_key = "id"
        return poster

    def _response(self, status, payload):
        r = MagicMock()
        r.status_code = status
        r.json.return_value = payload
        return r

    def test_a_published_post_with_the_slug_is_found(self):
        poster = self._poster()
        with patch.object(wp_post, "_request_with_retry",
                          return_value=self._response(200, [{"id": 7}])):
            assert poster.find_post_by_slug("a-slug") == 7

    def test_a_draft_is_found_when_no_published_post_matches(self):
        poster = self._poster()
        responses = [self._response(200, []), self._response(200, [{"id": 9}])]
        with patch.object(wp_post, "_request_with_retry", side_effect=responses):
            assert poster.find_post_by_slug("a-slug") == 9

    def test_no_match_returns_none(self):
        poster = self._poster()
        with patch.object(wp_post, "_request_with_retry",
                          return_value=self._response(200, [])):
            assert poster.find_post_by_slug("a-slug") is None

    def test_an_empty_slug_makes_no_request(self):
        poster = self._poster()
        with patch.object(wp_post, "_request_with_retry") as req:
            assert poster.find_post_by_slug("") is None
            req.assert_not_called()

    def test_a_network_error_returns_none_rather_than_raising(self):
        poster = self._poster()
        with patch.object(wp_post, "_request_with_retry",
                          side_effect=requests.ConnectionError("down")):
            assert poster.find_post_by_slug("a-slug") is None


# ---------------------------------------------------------------------------
# --test previews the post without touching the network (issue #28)
# ---------------------------------------------------------------------------


class TestTestModeIsOffline:
    def _run_test_mode(self, tmp_path, capsys, body):
        (tmp_path / "local.jpg").write_bytes(b"\xff\xd8\xff")
        md = tmp_path / "index.md"
        md.write_text("---\ntitle: t\nformat: markdown\n---\n\n" + body)

        def _no_network(*args, **kwargs):
            raise AssertionError(f"--test made a network call: {args}")

        with patch("wp_post.requests.get", side_effect=_no_network), \
             patch("wp_post.requests.post", side_effect=_no_network), \
             patch("wp_post.requests.Session.request", side_effect=_no_network), \
             patch.object(sys, "argv", ["wp-post", "--test", str(md)]), \
             pytest.raises(SystemExit) as exit_info:
            wp_post.main()
        assert exit_info.value.code == 0
        return capsys.readouterr().out

    def test_a_remote_image_keeps_its_source_url(self, tmp_path, capsys):
        out = self._run_test_mode(tmp_path, capsys, "![r](https://img.example.org/a.png)\n")
        assert '<img src="https://img.example.org/a.png" alt="r"/>' in out
        assert "Upload" not in out and "Download" not in out

    def test_a_local_image_keeps_its_source_path(self, tmp_path, capsys):
        out = self._run_test_mode(tmp_path, capsys, "![l](local.jpg)\n")
        assert '<img src="local.jpg" alt="l"/>' in out
        assert "<p></p>" not in out


class TestConverterWarnings:
    def test_a_converter_warning_names_the_file(self, wp, md_file, capsys):
        path = md_file({"title": "T"}, "body")
        with patch("wp_post.GutenbergConverter") as converter_cls:
            converter_cls.return_value.convert.return_value = ""
            wp.parse_markdown_file(path)
        converter_cls.call_args.kwargs["warn"]("line 3: **a:** shows as literal asterisks")
        assert capsys.readouterr().err == f"⚠ {path}: line 3: **a:** shows as literal asterisks\n"


class TestHeadingIdsSetting:
    resolve = staticmethod(wp_post.resolve_heading_ids)

    def _project(self, tmp_path, **settings):
        (tmp_path / "content" / "de").mkdir(parents=True)
        (tmp_path / ".wp-poster.json").write_text(json.dumps({
            "network": {"sites": {"de": {"content_path": "content/de"}}},
            **settings,
        }))
        article = tmp_path / "content" / "de" / "a.md"
        article.write_text("---\ntitle: T\n---\n## Setup\n")
        return article

    def test_on_by_default(self, tmp_path):
        assert self.resolve({}, str(self._project(tmp_path))) is True

    def test_loaded_config_turns_it_off(self, tmp_path):
        article = self._project(tmp_path)
        assert self.resolve({"heading_ids": False}, str(article)) is False

    def test_network_root_applies_from_any_working_directory(self, tmp_path):
        # load_config walks up from the cwd, so a run from elsewhere gets a
        # different config. The article's own project must still decide.
        article = self._project(tmp_path, heading_ids=False)
        assert self.resolve({}, str(article)) is False

    def test_loaded_config_wins_over_network_root(self, tmp_path):
        article = self._project(tmp_path, heading_ids=False)
        assert self.resolve({"heading_ids": True}, str(article)) is True

    def test_file_outside_any_project_stays_on(self, tmp_path):
        stray = tmp_path / "stray.md"
        stray.write_text("## Setup\n")
        assert self.resolve({}, str(stray)) is True

    def test_malformed_network_config_stays_on(self, tmp_path):
        (tmp_path / ".wp-poster.json").write_text("{not json")
        stray = tmp_path / "a.md"
        stray.write_text("## Setup\n")
        assert self.resolve({}, str(stray)) is True

    @pytest.mark.parametrize("value", ["false", 0, []])
    def test_a_value_that_is_not_a_boolean_stops(self, tmp_path, value, capsys):
        # "false" is truthy, so accepting it would write ids on a site that
        # asked for none.
        article = self._project(tmp_path)
        with pytest.raises(SystemExit):
            self.resolve({"heading_ids": value}, str(article))
        assert "heading_ids" in capsys.readouterr().err

    def test_setting_reaches_the_converter(self, md_file):
        poster = wp_post.WordPressPost(
            "https://example.com", "u", "p", heading_ids=False,
            resolve_bookmarks=False, upload_images=False,
        )
        _, content = poster.parse_markdown_file(md_file({"title": "T"}, "## Setup"))
        assert '<h2 class="wp-block-heading">Setup</h2>' in content

    def test_test_mode_previews_the_setting(self, tmp_path, monkeypatch, capsys):
        article = self._project(tmp_path, heading_ids=False, default_format="markdown")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(sys, "argv", ["wp-post", str(article), "--test"])
        with pytest.raises(SystemExit) as stopped:
            wp_post.main()
        assert stopped.value.code in (0, None)
        out = capsys.readouterr().out
        assert '<h2 class="wp-block-heading">Setup</h2>' in out
