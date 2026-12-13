# JobPostingTracker frontend

Use Node 22.24 or compatible Node 22.12+ and npm. From the repository root run

```sh
cd frontend
npm ci
npm run dev
```

Open the printed localhost URL. On a remote VM, forward port 5173 over SSH or your IDE and use localhost in the browser. Use HTTPS outside localhost for secure browser APIs such as crypto.randomUUID. No public listener is needed.

The default build browses the live company catalog using the frontend VM's Nginx proxy. Account features require a configured gateway and existing session. See [API integration](API.md).

For the simulated dashboard run `VITE_API_MODE=mock npm run dev`.

## Code map

- src/main.tsx and App.tsx mount the React dashboard and coordinate account, lists, pending mutations, errors and notifications.
- src/components contains company cards, native dialogs and the discovery form. src/style.css and skyline.svg provide the responsive layout and artwork.
- src/hooks/useSearch.ts debounces, aborts and discards obsolete searches.
- src/services/types.ts defines shared models and operations. index.ts selects the adapter and watches tasks. mock.ts simulates the server. backend.ts holds the live catalog and session-based gateway adapter.
- tests/service.test.mjs exercises the service with Node's test runner.

## Verification

Run npm run typecheck, npm run lint, npm test and npm run build separately. Build output goes to dist. Check the default catalog and search against the proxy. For the following walkthrough use mock mode.

1. In a fresh browser profile scroll and click whitespace. Examples stay visible. Click Add Company and continue with mock Google sign-in. The form reopens. Close it. The profile menu shows alex@example.com.
2. Type changes rapidly, ending with "  PpL  ". After 200 ms Apple should appear. Subscribe and check the count increases once. Apple disappears from search and suggestions. Reload to verify persistence. Hover or focus the green Subscribed button and click Unsubscribe. On touch devices tap Unsubscribe. Apple becomes eligible again. Collapse the list and refresh suggestions.
3. Search Northwind. No discovery starts until you choose Add New Company and Discover site. Refresh during processing. Review the simulated example.com address, reject and edit, or confirm. Only confirmation saves the company and subscribes you.
4. Use AI Discovery with Apple to see an existing match. Confirm twice across separate attempts and check only one Apple subscription exists.
5. In Manual Entry use Example Studio with https://example.org/invalid to simulate failed verification. Change to https://example.org/jobs and confirm. A malformed URL should fail before submission.
6. Try company names Fail, Expired and Timeout individually. Expect verification failure, expiration and a timeout after about 12 seconds. Switch methods or retry. Close stops watching and clears the resume pointer. It does not cancel server work.
7. Sign out and sign back in. The same demo profile persists. To simulate session expiry remove only jpt.demo.v1 from local storage while signed in and click Refresh. To reset fully also remove jpt.task.demo.demo from session storage and reload.
8. At 360px check for sideways scrolling. Tab through buttons and results. Escape dismisses dialogs and menus.

Mock data is local to one browser profile, with one simulated user and 31 seed companies. No real OAuth, AI, site checks, crawling or email delivery occurs. Generated links are placeholders. Job title, location and notification preferences mentioned in V5 remain outside this release.
