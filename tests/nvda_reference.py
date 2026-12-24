"""A made-up commands page in the shape of NVDA's keyCommands.html. NVDA's own is read in e2e."""

PAGE = """<h1>Made-up reference</h1>
<ul><li><a href="#BrowseMode">Contents: a link, not a command</a></li></ul>
<h2 id="NavigatingWithNVDA">Navigating</h2>
<h3>Focus</h3>
<table>
<thead><tr><th>Name</th><th>Desktop key</th><th>Laptop key</th><th>Description</th></tr></thead>
<tbody>
<tr><td>Report title</td><td>NVDA+t</td><td>NVDA+t</td><td>Says the window title</td></tr>
<tr><td>Toggle sleep mode</td><td>NVDA+shift+s</td><td>NVDA+shift+z</td><td></td></tr>
<tr><td>Has no key</td><td>None</td><td>None</td><td></td></tr>
</tbody>
</table>
<h3>System</h3>
<table>
<thead><tr><th>Name</th><th>key</th><th>Description</th></tr></thead>
<tbody><tr><td>Report date/time</td><td>NVDA+f12</td><td>Says the time</td></tr></tbody>
</table>
<h2 id="BrowseMode">Browse Mode</h2>
<h3>Single Letter Navigation</h3>
<ul>
<li>h: heading</li>
<li>1 to 9: headings at levels 1 to 9 respectively</li>
</ul>
<h2 id="SupportedBrailleDisplays">Braille Displays</h2>
<table>
<thead><tr><th>Name</th><th>Key</th></tr></thead>
<tbody><tr><td>Report title</td><td>l1+up</td></tr></tbody>
</table>
"""
