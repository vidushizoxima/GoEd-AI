import asyncio
import aiosmtplib
from email.message import EmailMessage
 
async def test():
    msg = EmailMessage()
    msg.set_content("Test message")
    msg["Subject"] = "Hello"
    msg["From"] = "roshnizoxima@gmail.com"
    msg["To"] = "roshnizoxima@gmail.com" # Sending to yourself to test
 
    try:
        print("Connecting to Gmail...")
        await aiosmtplib.send(
            msg,
            hostname="smtp.gmail.com",
            port=587,
            username="roshnizoxima@gmail.com",
            password="kwfflfamkpdhmxzm", # Use the App Password
            start_tls=True,
        )
        print("Success! Your credentials are correct.")
    except Exception as e:
        print(f"Failed: {e}")
 
asyncio.run(test())