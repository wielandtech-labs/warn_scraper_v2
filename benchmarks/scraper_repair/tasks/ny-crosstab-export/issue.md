PARSE_RAISED: NY (New York)

    UnicodeDecodeError: 'utf-8' codec can't decode byte 0xff in position 0:
    invalid start byte

incident/source.csv is the state's export, cut down to its first 5 notices. The
scraper expects at least 10, so VALIDATE will say ok=False for this file even
when it is read correctly.
