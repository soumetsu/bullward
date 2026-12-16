# Prompt 68 · UI feedback: indicators, order controls, mini quote, and dark mode

Browser design feedback submitted for `http://127.0.0.1:5175/`:

1. **Indicators panel (`section.panel.tool-panel:nth-of-type(2)`)**: Completely remove this area and the feature of adding indicators. Indicators should just be toggleable, retaining the indicator toggler at the top of the chart.
2. **Order ticket buttons (`button.primary-action` "Shares")**: Do not make `Shares` green. Give `Buy`, `Sell`, and `Close position` green and red colors. Remove `Hold` and `Wait`. Make `Options chain` a different type of button in a way that fits the UX/UI.
3. **Order mini quote (`div.order-quote`)**: Add the color-coded price change to the mini quote in the order window.
4. **Dark mode (`button.theme-toggle`)**: Dark mode is too greenish and has issues showing red and green colors in percentage changes. Change the dark mode background to black instead of dark green and ensure red/green percentage changes display properly.
