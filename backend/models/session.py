from pydantic import BaseModel, Field
from typing import Optional, List
from datetime import datetime

from models.text_limits import NoteText, ShortText


class ContactInfo(BaseModel):
    email: str = ""
    phone: str = ""
    linkedin: str = ""
    location: str = ""


class ExperienceItem(BaseModel):
    company: str = ""
    role: str = ""
    dates: str = ""
    bullets: List[str] = []


class EducationItem(BaseModel):
    institution: str = ""
    degree: str = ""
    dates: str = ""


class GeneratedResume(BaseModel):
    name: str = ""
    contact: ContactInfo = ContactInfo()
    summary: str = ""
    experience: List[ExperienceItem] = []
    education: List[EducationItem] = []
    skills: List[str] = []
    certifications: List[str] = []


class WorkStyle(BaseModel):
    work_pace: ShortText = ""           # "Structured / deadline-driven" | "Flexible / exploratory"
    problem_solving: ShortText = ""     # "Analytical / data-first" | "Creative / intuition-first"
    communication: ShortText = ""       # "Direct / async" | "Collaborative / sync"
    environment: ShortText = ""         # "Remote" | "Hybrid" | "Office"


class UserProfile(BaseModel):
    full_name: ShortText
    email: ShortText
    phone: ShortText = ""
    linkedin: ShortText = ""
    github_username: ShortText = ""
    location: ShortText = ""
    target_role: NoteText = ""
    preferred_tone: ShortText = "Professional"
    key_skills: List[NoteText] = Field(default=[], max_length=100)
    additional_notes: NoteText = ""
    work_style: WorkStyle = WorkStyle()


class EvaluatorResult(BaseModel):
    model: str
    score: int
    suggestions: List[str] = []


class EvalCycle(BaseModel):
    cycle: int
    evaluator_results: List[EvaluatorResult] = []
    min_score: int = 0
    all_passed: bool = False
    timestamp: Optional[datetime] = None


class OutputFiles(BaseModel):
    docx_file_id: Optional[str] = None
    pdf_file_id: Optional[str] = None
