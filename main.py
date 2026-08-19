from fastapi import FastAPI, Request, Response    
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

# init limiter and fastapi
limiter = Limiter(key_func=get_remote_address)
app = FastAPI()
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# calling the function to limit requests
@app.get("/")
@limiter.limit("2/minute")
async def home(request: Request):
    return {"message": "Welcome to the rate limited API!"}


@app.get("/home")
@limiter.limit("5/minutes")
async def rate__lim(request: Request, response: Response):
    return {"key":"value"}