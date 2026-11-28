import { AuditLog } from './audit-log.entity';
import { ChatMessage } from './chat-message.entity';
import { ExamImage } from './exam-image.entity';
import { Exam } from './exam.entity';
import { Patient } from './patient.entity';
import { Report } from './report.entity';
import { Session } from './session.entity';
import { User } from './user.entity';

export const ENTITIES = [User, Session, Patient, Exam, ExamImage, Report, AuditLog, ChatMessage];
export { AuditLog, ChatMessage, Exam, ExamImage, Patient, Report, Session, User };
export * from './enums';
export type { CoupeAnalysee, RepereIA } from './report.entity';
export type { CoupeMontree } from './chat-message.entity';
