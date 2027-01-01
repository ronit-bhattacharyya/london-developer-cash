# Search layout checks

On 1 January 2027, Chrome headless loaded the standalone page against a temporary index built from this checkout's `parsed/` data. The screenshots in this directory show the landing page at 390 × 844 and 1280 × 720, and the Southwark browse results and comparison view at phone width.

At 320, 390 and 720 CSS pixels the landing and comparison pages had no document-level horizontal overflow. The borough selector and Find funding button were visible without scrolling at 390 × 844 and 1280 × 720. Empty initial query, borough and results were observed. At 390 and 1280 pixels, browsing Southwark returned ten records with ten source links and ten question actions. Arrow-key navigation moved focus and selected state between tabs at all four tested widths.

The automated Node tests cover the clipboard success and failure paths. Clipboard feedback did not complete in the headless browser session, so actual clipboard copying still needs a human browser check. These checks do not measure task completion time, comprehension, assistive-technology operation or 200% browser zoom.

A comparison link restored Southwark, S106 and funded-work filters at 390 pixels, displaying five matching records without horizontal overflow. The comparison tests check that the CSV uses the same filtered data, keeps unknown and withheld amounts separate, handles empty results and protects spreadsheet formulas. A separate in-app browser check downloaded the all-authority coverage CSV. The downloaded file contained 70 rows, matching the 70 measures shown, with separate build and last-run timestamps. The filtered CSV is covered by the automated tests; its interactive download was not checked.
