from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options

opts = Options()
opts.add_experimental_option("debuggerAddress", "127.0.0.1:9222")
d = webdriver.Chrome(options=opts)

sel = "div[data-view-name='search-entity-result-universal-template']"
cards = d.find_elements(By.CSS_SELECTOR, sel)
print(f"Found {len(cards)} cards")
if cards:
    print("\n--- INNER HTML (first card, first 3000 chars) ---")
    print(cards[0].get_attribute("innerHTML")[:3000])
