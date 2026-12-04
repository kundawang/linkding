---
title: "Auto tagging"
description: "How to automatically assign tags to bookmarks based on predefined rules"
---

Auto tagging allows to automatically add tags to bookmarks based on predefined rules. This makes categorizing commonly
bookmarked websites easier and faster.

Auto tagging rules can be defined in the profile settings. Each rule maps a URL pattern to one or more tags. For
example:

```
youtube.com video
reddit.com/r/Music music reddit
```

When a bookmark is created or updated, the URL of the bookmark is parsed to extract the hostname, path, query
string and fragment. These components are then compared against the patterns defined in the auto tagging rules. If all components
match, the tags associated with the rule are added to the bookmark. Both the bookmark form in the web interface and the
browser extension will show a preview of the tags that will be added based on the auto tagging rules.

The URL matching works like this:

- **Hostname Matching**: The hostname of the bookmark URL is compared to the hostname in the rule. If the rule does not
  specify a subdomain, it matches all subdomains. For example, a rule with `youtube.com` will match both
  `www.youtube.com` and `m.youtube.com`. If a subdomain is specified in the rule, it will only match that subdomain. For
  example, a rule with `gist.github.com` will only match `gist.github.com`.
- **Path Matching**: The path of the bookmark URL is compared to the path in the rule. If the rule does not specify a
  path, it matches all paths. For example, a rule with `reddit.com` will match `reddit.com/r/music`,
  `reddit.com/r/gaming`, etc. If a path is specified in the rule, it will only match that path and all its subpaths. For
  example, a rule with `reddit.com/r/music` will match `reddit.com/r/music`, `reddit.com/r/music/new`, etc.
- **Query String Matching**: The query string parameters of the bookmark URL are compared to those in the rule. If the
  rule does not specify any query string parameters, it matches all query strings. If the rule specifies a query string
  it will only match if the bookmark URL contains all the specified query string parameters with their respective
  values.
- **Fragment Matching**: The URL fragment (part after the # symbol) is also compared when present in a rule. If the rule
  specifies a fragment, it will match any URL whose fragment starts with the specified fragment. For example, a rule with
  `example.com/#/projects` will match URLs like `example.com/#/projects/123` or `example.com/#/projects/456`.

Note that URL matching currently does not support any kind of wildcards. Rule matching only works based on the URL, not
on the content of the website or any other aspect of the bookmark.

## Example

Consider the following auto tagging rule:

```
reddit.com/r/Music music reddit
```

When adding a bookmark for a URL like `https://www.reddit.com/r/Music/comments/...`, the auto tagging mechanism will:

1. Parse the URL to extract the hostname (`www.reddit.com`), path (`/r/Music/comments/...`), and query string (none).
2. Match the hostname against the pattern. The domain `reddit.com` matches. Since the rule does not specify a subdomain,
   it also matches `www.reddit.com`.
3. Match the path against the pattern. The path `/r/Music` also matches the nested path `/r/Music/comments/...`.
4. Match the query string. Since the rule does not specify a query string, it matches all query strings.
5. The tags `music` and `reddit` will be added to the bookmark.

## AI tag suggestions

URL based rules can only match known domains. For bookmarks whose domain has no rule, linkding can additionally suggest
tags based on the bookmark title, description and notes, using an AI model. This is a separate, opt-in flow: rule based
auto tagging continues to work as described above, and its result is never replaced by AI suggestions.

The feature requires the server operator to configure [`LD_AI_TAG_SUGGESTIONS_API_KEY`](/options/#ld_ai_tag_suggestions_api_key).
Users then enable **AI tag suggestions** in their profile settings. The action only appears in the bulk edit bar when
the feature is available and enabled.

### How it works

1. Select bookmarks in the bookmark list and choose **Suggest tags with AI** in the bulk edit bar.
2. linkding sends only the title, description and notes of the selected bookmarks to the configured model. The bookmark
   URL, ids and owner information are not part of the prompt. The list of existing tag names for the current user is sent
   as well, so the model can only pick from that vocabulary.
3. The model returns candidate tags with a short reason for each suggestion. linkding discards candidates that are not
   existing tags of the user, duplicates, tags the bookmark already has, and invalid tag names before showing anything.
4. A preview lists the candidates per bookmark. Nothing has been saved at this point.
5. The user can uncheck candidates and confirm. Only confirmed tags are added. Existing tags, including those added by
   URL based auto tagging rules, are kept.

### Failure handling

If the model request fails, or the model quota is reached, the request is reported to the user and **nothing is changed**.
Bookmarks keep their existing tags, including tags from auto tagging rules. The same applies when the feature is not
configured or not enabled for the profile.

### Data handling

Only the text fields mentioned above are sent to the model, and only for the current user's own bookmarks. Bookmarks of
other users are never included in a suggestion request, and the confirmed selections are re-validated against the
current user's tags and bookmarks before they are written. Deleted bookmarks are skipped.
