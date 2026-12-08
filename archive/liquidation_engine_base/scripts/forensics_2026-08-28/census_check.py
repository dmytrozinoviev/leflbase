import json, urllib.request
Q = """query($chainId: Int!, $first: Int!, $skip: Int!, $marketId: [String!]) {
  marketPositions(first: $first, skip: $skip,
    where: { chainId_in: [$chainId], marketUniqueKey_in: $marketId, borrowShares_gte: 1 }) {
    items { user { address } market { uniqueKey } }
    pageInfo { countTotal }
  }
}"""
def gql(v):
    req = urllib.request.Request("https://blue-api.morpho.org/graphql",
        data=json.dumps({"query": Q, "variables": v}).encode(),
        headers={"content-type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())
tgt = "0xdf9af3cd11f9ccd73988e51415f25dfb3d0cd85b"
for mid, label in [("0xd7520ad198b497b6eb75bc690268f4597630dbc12e305e9d4105843bab36e41d","cbADA/USDC"),
                   ("0x73527ddd796e6d4f48387adaae36f6f3d49d606d7f2a15eb0c931416a58875d8","cbDOGE/USDC")]:
    skip, found, total, n = 0, False, None, 0
    while True:
        r = gql({"chainId": 8453, "first": 100, "skip": skip, "marketId": [mid]})
        if "errors" in r:
            print(label, "ERR", json.dumps(r["errors"])[:300]); break
        mp = r["data"]["marketPositions"]
        total = mp["pageInfo"]["countTotal"]
        items = mp["items"]
        n += len(items)
        for it in items:
            if it["user"]["address"].lower() == tgt: found = True
        if len(items) < 100 or skip > 3000: break
        skip += 100
    print(f"{label}: borrowers_with_debt={total} scanned={n} target_present={found}")
