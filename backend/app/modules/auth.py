from fastapi import APIRouter, Depends, HTTPException, status, Header
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from pydantic import BaseModel, EmailStr
from app.db.database import get_db
from app.db.models import User
from app.core.security import (
    get_password_hash, 
    verify_password, 
    create_access_token, 
    encrypt_pii,
    decrypt_pii
)
import asyncio
import random
import os
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from fastapi import BackgroundTasks
import threading
from cryptography.fernet import InvalidToken

def send_mfa_email(target_email: str, otp: str):
    # ALWAYS print OTP to command line for fast hackathon testing
    print(f"\n[{target_email}] 🔒 Your MFA OTP is: {otp}\n")

    smtp_server = os.getenv("SMTP_SERVER", "smtp.gmail.com")
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    smtp_user = os.getenv("SMTP_EMAIL")
    smtp_pass = os.getenv("SMTP_PASSWORD")

    if not smtp_user or "your_email" in smtp_user:
        print(f"SMTP Mock: Email not configured, skipping actual email send.")
        return

    try:
        msg = MIMEMultipart()
        msg['From'] = smtp_user
        msg['To'] = target_email
        msg['Subject'] = "Nexus Control Tower - MFA Required"
        
        body = f"""
        <html>
          <body>
            <h2>Nexus Access Verification</h2>
            <p>Your authorization code is:</p>
            <h1 style="letter-spacing: 5px; color: #0ea5e9;">{otp}</h1>
          </body>
        </html>
        """
        msg.attach(MIMEText(body, 'html'))
        
        server = smtplib.SMTP(smtp_server, smtp_port, timeout=5)
        server.starttls()
        server.login(smtp_user, smtp_pass)
        server.send_message(msg)
        server.quit()
        print(f"OTP successfully emailed to {target_email}")
    except Exception as e:
        print(f"Failed to send OTP email: {e}")

router = APIRouter()


async def find_user_by_email(db: AsyncSession, email: str) -> User | None:
    """Find a user by decrypted email, skipping records encrypted with an old key."""
    result = await db.execute(select(User))
    for user in result.scalars().all():
        try:
            if decrypt_pii(user.encrypted_email) == email:
                return user
        except InvalidToken:
            continue
    return None


class UserCreate(BaseModel):
    email: EmailStr
    password: str
    full_name: str = ""

class UserLogin(BaseModel):
    email: EmailStr
    password: str

class MFARequest(BaseModel):
    email: EmailStr
    otp: str

@router.post("/register")
async def register(user_in: UserCreate, db: AsyncSession = Depends(get_db)):
    # Sanitize
    email = user_in.email.strip().lower()
    encrypted_email = encrypt_pii(email)
    
    if await find_user_by_email(db, email):
        raise HTTPException(status_code=400, detail="Email already registered")
        
    new_user = User(
        encrypted_email=encrypted_email,
        encrypted_full_name=encrypt_pii(user_in.full_name) if user_in.full_name else None,
        hashed_password=get_password_hash(user_in.password),
        role="User",
        mfa_enabled=False
    )
    db.add(new_user)
    await db.commit()
    await db.refresh(new_user)

    access_token = create_access_token(subject=new_user.id, roles=new_user.role)
    return {
        "msg": "User created successfully.",
        "access_token": access_token,
        "token_type": "bearer",
        "mfa_pending": False,
    }

@router.post("/login")
async def login(user_in: UserLogin, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db)):
    email = user_in.email.strip().lower()
    user = await find_user_by_email(db, email)
            
    if not user or not verify_password(user_in.password, user.hashed_password):
        raise HTTPException(status_code=401, detail="Incorrect email or password")

    if os.getenv("ENABLE_MFA", "false").lower() == "true" and user.mfa_enabled:
        otp = str(random.randint(100000, 999999))
        user.mfa_secret = otp
        print(f"DEBUG: Setting MFA secret for {email} to {otp}")
        await db.commit()
        await db.refresh(user)
        threading.Thread(target=send_mfa_email, args=(email, otp), daemon=True).start()
        return {"msg": "MFA required", "mfa_pending": True}
        
    access_token = create_access_token(subject=user.id, roles=user.role)
    return {"access_token": access_token, "token_type": "bearer", "mfa_pending": False}

@router.post("/verify-mfa")
async def verify_mfa(mfa_in: MFARequest, db: AsyncSession = Depends(get_db)):
    email = mfa_in.email.strip().lower()
    otp_input = mfa_in.otp.strip()

    # 🔍 Find fresh user state from DB
    user = await find_user_by_email(db, email)
    
    if not user:
        print(f"DEBUG: MFA failed - User {email} not found")
        raise HTTPException(status_code=401, detail="User not found")

    print(f"DEBUG: MFA Verification for {email}: Input='{otp_input}', Stored='{user.mfa_secret}'")
    
    if user.mfa_secret != otp_input:
        print(f"DEBUG: OTP mismatch! {user.mfa_secret} vs {otp_input}")
        raise HTTPException(status_code=401, detail="Invalid OTP")
        
    # clear OTP
    user.mfa_secret = None
    await db.commit()
    
    access_token = create_access_token(subject=user.id, roles=user.role)
    return {"access_token": access_token, "token_type": "bearer", "mfa_pending": False}

@router.post("/oauth/google")
async def google_oauth_login(token: str = Header(...), db: AsyncSession = Depends(get_db)):
    # Real Google OAuth Verification
    from google.oauth2 import id_token
    from google.auth.transport import requests as google_requests
    from app.core.config import settings

    audience = settings.GOOGLE_CLIENT_ID.strip() if settings.GOOGLE_CLIENT_ID else None
    try:
        # Verify the ID token off the async event loop; pass None if audience is unset
        idinfo = await asyncio.to_thread(
            id_token.verify_oauth2_token,
            token,
            google_requests.Request(),
            audience,
        )

        # Basic Profile and Email
        email = idinfo['email'].strip().lower()
        full_name = idinfo.get('name', '')
        
        print(f"DEBUG: [oauth] Verified Google User {email}")
    except Exception as e:
        print(f"DEBUG: [oauth] Google Token Invalid: {e}")
        raise HTTPException(401, f"Invalid Google Token: {e}")
        
    # Find or Create User
    user = await find_user_by_email(db, email)
    
    if not user:
        print(f"DEBUG: [oauth] Creating new user for {email}")
        user = User(
            encrypted_email=encrypt_pii(email),
            encrypted_full_name=encrypt_pii(full_name) if full_name else None,
            hashed_password=get_password_hash("oauth_stub_" + str(random.random())),
            role="User",
            mfa_enabled=False 
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)

    access_token = create_access_token(subject=user.id, roles=user.role)
    return {"access_token": access_token, "token_type": "bearer", "mfa_pending": False}
