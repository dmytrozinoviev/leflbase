import asyncio, json, time, sys, websockets
URL="wss://svr-bid-endpoint.chain.link/ws/solver"
DUR=float(sys.argv[1]) if len(sys.argv)>1 else 60
async def main():
    t0=time.time()
    async with websockets.connect(URL, max_size=2**24, open_timeout=15) as ws:
        print("connected", round(time.time()-t0,2),"s", flush=True)
        await ws.send(json.dumps({"jsonrpc":"2.0","id":1,"method":"solver_subscribe","params":["userOperations"]}))
        n=0
        while time.time()-t0<DUR:
            try: m=await asyncio.wait_for(ws.recv(), timeout=DUR-(time.time()-t0))
            except asyncio.TimeoutError: break
            n+=1; print(json.dumps({"t":time.time(),"m":json.loads(m)}), flush=True)
        print("msgs",n)
asyncio.run(main())
