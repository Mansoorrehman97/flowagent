# Evidence: Google AI Studio / Gemini API usage

FlowAgent's agents call the **Gemini API** with a key created in **Google AI Studio** (project "Default Gemini Project").

| Screenshot | What it shows |
|---|---|
| `ai-studio-api-keys.png` | API keys created in Google AI Studio for the project (keys masked) |
| `ai-studio-gemini-usage.png` | Gemini API usage over the last 28 days: **229 requests, 276K input tokens, 37K output tokens**, plus the 429 quota errors the app handles with caching and model fallback |
| `ai-studio-usage-per-model.png` | Usage split across **Gemini 2.5 Flash, Gemini 3.5 Flash Lite and Gemini 3.6 Flash**: the app's automatic model-fallback chain in action |

![API keys](ai-studio-api-keys.png)
![Gemini API usage](ai-studio-gemini-usage.png)
![Usage per model](ai-studio-usage-per-model.png)
