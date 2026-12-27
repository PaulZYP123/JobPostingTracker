# Dashboard loading delay for returning users

[V5 issue 7](../V5%20%28second%20sprint%29/Issues.md#issue-7--dashboard-lags-when-returning-users-open-it) reports a delay when returning users open the dashboard. The V6 solution is to check the session once and start loading the company catalog at the same time.

## Likely causes

V5 reported two session checks during startup. The second check adds a network round trip even though the first response already identifies the user. V5 also loaded subscriptions and companies one after the other. That made the dashboard wait for both requests in sequence, even though the company catalog can load independently.

## Parallel loading sequence

![Opening the website starts session and company requests together. The session supplies user info and starts the subscription request. Both lists feed the filter before the dashboard appears.](images/DashboardLoading.png)

1. **Open the website.** Start the session check and company catalog request together.
2. **Restore the session.** Show the user’s information as soon as the session resolves. Reuse the returned user ID to request active subscriptions. If the visitor is signed out, skip the subscription request.
3. **Combine the lists.** Wait for both lists before filtering, even if the catalog arrives first. Remove subscribed company IDs from the companies available to follow.
4. **Display the dashboard.** Show subscriptions and remaining companies separately. If either request fails, offer a retry instead of treating missing data as an empty list.

The [frontend’s restore function](../../frontend/src/services/backend.ts) already implements this sequence using `Promise.allSettled`. The catalog request overlaps the session and subscription requests. The slower of those two branches determines when the lists are ready.

## How to verify

Open the browser’s Network panel and reload with a valid session and caching disabled. Confirm that `/auth/session` runs once, `/companies` starts while the session check is in progress, and `/subscriptions` starts after the session returns. Check that a followed company appears only in the subscription list regardless of which list finishes first.

Compare the time from navigation to both lists appearing under the same network conditions in V5 and V6. The expected improvement comes from eliminating the duplicate lookup and overlapping requests. No timing measurements are included here.
