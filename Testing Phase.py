import pandas as pd
import seaborn as sns

price_history = pd.read_csv(r'C:\Users\brian\OneDrive\Desktop\Personal Projects\archive\tcg_price_history.csv')

clean_history = price_history[price_history["category_id"]==1]

print(clean_history.head(10))  