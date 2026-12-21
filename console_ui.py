"""Presentation metadata for the Social OSINT Query Console."""

from __future__ import annotations

import os
from datetime import date
from typing import Any, Callable

# Preserve the module keys and source classifications supplied by plugins.
# These short names only affect the directory. Unknown plugins remain discoverable.
SECTIONS = (
    ("platforms", "Platform APIs", (
        ("x_recent_search", "filer", "X Recent Search", "Search recent public posts by account, keyword, hashtag or conversation."),
        ("meta_facebook_page_content_search", "posts", "Facebook Page Posts & Comments", "Collect visible Page posts and top-level comments with the Graph API."),
        ("meta_ad_library_search", "ads", "Meta Ad Library", "Find public ads served on Facebook, Instagram and Threads."),
        ("x_full_archive_search", "history", "X Full Archive Search", "Search historical posts within the dates covered by your API access."),
        ("x_conversation_replies_scan", "reply", "X Conversation Replies", "Trace recent replies using conversation IDs."),
        ("x_user_lookup", "person", "X User Lookup", "Resolve account handles to user IDs and public profile details."),
        ("x_user_timeline_scan", "activity", "X User Timeline", "Scan posts from selected accounts for review terms."),
        ("meta_ad_library_enhanced", "review", "Meta Ad Watch", "Review ads by Page ID or keyword and flag matching terms."),
        ("google_political_ads_search", "data", "Google Political Ads", "Search political advertising disclosures using BigQuery."),
        ("youtube_channel_scan", "video", "YouTube Channel Scan", "Review videos and comments from selected channels."),
        ("youtube_keyword_search", "filer", "YouTube Video Search", "Find videos matching a keyword or phrase."),
        ("youtube_video_comments_scan", "posts", "YouTube Comments", "Review comments on selected videos and flag matching terms."),
    )),
    ("bluesky", "Bluesky", (
        ("bluesky_keyword_search", "search", "Keyword Search", "Search public Bluesky posts across the network or within selected accounts."),
        ("bluesky_author_feed_scan", "activity", "Author Feed Scan", "Scan feeds for candidate, lobbying or custom terms."),
        ("bluesky_profile_lookup", "person", "Profile Lookup", "Check account handles and export public profile details."),
    )),
    ("browser", "Browser-Assisted", (
        ("social_media_archive", "archive", "Social Media Archive", "Plan and queue Browsertrix captures of Facebook, Instagram and X posts."),
        ("web_page_inspector", "globe", "Web Page Technology & Data-Flow Inspector", "Review site metadata, forms, storage and third-party connections."),
        ("linkedin_profile_collector_v1", "people", "LinkedIn Profile Collector", "Collect profile fields visible to your signed-in browser."),
        ("linkedin_evidence_capture_v1", "camera", "LinkedIn Evidence Capture", "Save snapshots of visible profile pages and selected sections."),
    )),
    ("research", "Restricted APIs", (
        ("meta_content_library_search", "document", "Meta Content Library", "Preview the search form. A project-specific connection is still required."),
        ("tiktok_research_video_search", "video", "TikTok Video Search", "Find videos by keyword, account, region or hashtag."),
        ("tiktok_video_comments_scan", "posts", "TikTok Video Comments", "Review comments on selected videos for matching terms."),
        ("tiktok_user_info_lookup", "person", "TikTok User Lookup", "Look up profile information for selected accounts."),
        ("tiktok_user_network_lookup", "network", "TikTok User Network", "Preview network lookup settings. Live collection is unavailable."),
        ("tiktok_commercial_ads_search", "ads", "TikTok Commercial Ads", "Search ad disclosures by advertiser, country and keyword."),
    )),
    ("tools", "Archives & Tools", (
        ("osint_wayback_lookup", "history", "Wayback Lookup", "Find archived versions of a URL or request a new public capture."),
        ("osint_common_crawl_lookup", "globe", "Common Crawl Lookup", "Look up indexed URLs and domains in a crawl collection."),
        ("osint_gdelt_search", "document", "GDELT News Search", "Find news coverage of a topic within a date range."),
        ("google_ads_transparency_link_builder", "link", "Google Ads Transparency Links", "Build links for manual research in the Ads Transparency Center."),
        ("osint_open_measures_search", "filer", "Open Measures Search", "Search selected platforms using the Open Measures API."),
        ("spiderfoot_entity_enrichment", "network", "SpiderFoot Entity Enrichment", "Review a scan or submit targets to a configured SpiderFoot instance."),
        ("instagram_instaloader_public_profile", "camera", "Instagram Public Profiles", "Collect public posts with the optional Instaloader tool when enabled."),
    )),
)
ICONS = {key: glyph for _, _, entries in SECTIONS for key, glyph, _, _ in entries}


def directory(registry: dict[str, Any], can_run: Callable[[str], bool]) -> list:
    available = {key for key in registry if can_run(key)}
    groups = []
    for slug, title, entries in SECTIONS:
        visible = [entry for entry in entries if entry[0] in available]
        if visible:
            groups.append((slug, title, visible))
    extras = []
    for key in sorted(available - ICONS.keys()):
        meta = registry[key].META
        extras.append((key, "module", meta["name"], meta.get("description", "")))
    if extras:
        groups.append(("other", "Other Modules", extras))
    return groups


def template_context(**extra: Any) -> dict[str, Any]:
    return {
        "year": date.today().year,
        "directory": directory,
        "glyph": ICONS.get(extra.get("qkey"), "module"),
        "toolbox_home_url": os.environ.get("TOOLBOX_HOME_URL", "").strip(),
        **extra,
    }
