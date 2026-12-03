# UI pagination

The server-rendered UI pages device controls and the installed and available voice lists independently (10 per page). Status pages conversation turns and log lines independently (20 per page), opening on the most recent page by default. Conversation history remains limited to entries found in the most recent 500 log lines. Paging only limits rendered items; device discovery and voice catalog fetching still retrieve their complete lists. Pagination links preserve other query parameters and work without JavaScript.
