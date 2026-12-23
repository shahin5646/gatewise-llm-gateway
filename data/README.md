# Data

All data here is made up (TEST-01).

```bash
python3 data/generate.py
```

It writes `generated/requests.jsonl`: messages in English, Bangla and Banglish, each with the personal values a detector must find (`expected`) and look-alikes it must leave alone (`keep`). The same seed gives the same file.

Mobile numbers are shaped to look fake, but Bangladesh has no reserved test range that this project knows of. **Never call or text them.** Emails use `example.com` and `example.org`, which are reserved for examples.

Generated messages are templates, so a good score here does not prove the detector works on real writing. Add hand-written cases to the test set.
