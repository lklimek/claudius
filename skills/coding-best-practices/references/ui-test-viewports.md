# UI Test Viewports

Sizes for testing web and desktop GUI layouts (egui included). Data: StatCounter worldwide screen resolutions, Nov 2025 – Nov 2026 (retrieved 2026-12-09). Device share over that period: mobile 53.8%, desktop 44.7%, tablet 1.5%.

StatCounter reports **screen** size in **logical (CSS) pixels**. A browser viewport or app window is smaller: browser UI, taskbars and docks take space. Test the viewport or window you actually get, not the nominal screen.

## Recommended sizes

| ID | Class | Size (logical px) | Share in class | Why |
|---|---|---|---|---|
| V1 | Desktop, minimum | 1280x720 | 4.2% | Smallest common desktop size, excluding 800x600 (5.1%) and phone-sized entries (likely VMs, headless browsers, phones in desktop mode); also 1920x1080 at 150% scaling. Screens at or above it in both dimensions: 60.1% of desktop (of 71.8% in the top 20). |
| V2 | Desktop, common laptop | 1366x768, 1536x864 | 6.4%, 8.0% | Budget laptops; 1536x864 is 1920x1080 at 125% scaling. |
| V3 | Desktop, primary | 1920x1080 | 21.7% | Most common desktop size. |
| V4 | Desktop, large | 2560x1440 | 3.2% | Checks that content does not stretch or float in empty space. |
| V5 | Phone, minimum | 360x800 (and 375x667 for height) | 9.4%, 1.6% | 360 is the narrowest common width: every top-20 phone size is 360 or wider. 375x667 (small iPhones) is the shortest. |
| V6 | Phone, primary | 390x844, 414x896 | 6.3%, 11.4% | Most common iPhone sizes; together with 360x800 they cover 27% of phones. |
| V7 | Tablet | 768x1024 portrait, 1024x768 landscape | 10.0% (768x1024) | Most common tablet size. The data cannot show orientation (iPads report portrait), so test both. |
| V8 | Tablet, large | 800x1280, 820x1180 portrait | 7.4%, 6.5% | Common Android tablet; current iPads. |
| V9 | Tablet, narrow | 601x962 portrait | 2.9% | Tablets 534–744 px wide (small Android tablets, iPad mini; 11.8% of tablets) sit between phone and full-size iPad widths. |

Minimum supported: 360 px wide on phones and 1280x720 on desktop, unless the product states otherwise. Below the minimum, the layout must not break (no overlapping or unreachable controls, at most scrolling).

## Scaling and pixels

- Logical px = physical px / scale factor. Windows defaults to 125% or 150% on many laptops, so a 1920x1080 panel reports 1536x864 or 1280x720. Phones run at 2x–4x (QHD Android up to ~3.75x).
- Test at least one scale factor above 1 (125% or 150% desktop, 2x phone). Blurry raster assets, 1 px borders and hard-coded pixel sizes show up there.
- egui and other desktop toolkits: size windows in logical points (egui `pixels_per_point`), test the minimum window size and a 1.25 or 1.5 scale factor, and check that text and controls stay readable at the default font size.
- Desktop windows are resizable: test narrow and short windows, not only maximized ones.

## When to add sizes

- The product's own analytics beat global statistics. When they exist, test the top sizes from them instead.
- The audience differs from the worldwide mix (e.g. desktop-heavy business tools, a regional market, a kiosk or fixed device): add its sizes.
- The layout has breakpoints: test just below and just above each one.

## Sources

- StatCounter Global Stats, Screen Resolution Stats Worldwide, all platforms, desktop, mobile and tablet, Nov 2025 – Nov 2026: https://gs.statcounter.com/screen-resolution-stats (retrieved 2026-12-09).
- StatCounter Global Stats, Desktop vs Mobile vs Tablet Market Share Worldwide, Nov 2025 – Nov 2026: https://gs.statcounter.com/platform-market-share/desktop-mobile-tablet (retrieved 2026-12-09).
