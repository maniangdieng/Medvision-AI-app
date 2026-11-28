import { Column, CreateDateColumn, Entity, Index, ManyToOne, PrimaryGeneratedColumn } from 'typeorm';
import { Exam } from './exam.entity';
import { User } from './user.entity';

/** Coupe montrée par l'IA dans une réponse, avec les zones encadrées (millièmes de l'image). */
export interface CoupeMontree {
  coupe: number; legende: string; boites: { boite: [number, number, number, number]; libelle: string }[];
}

/** Échange entre le radiologue et l'IA à propos du compte rendu proposé (traçabilité de la vérification). */
@Entity('messages_ia')
@Index(['examen', 'creeLe'])
export class ChatMessage {
  @PrimaryGeneratedColumn('uuid') id!: string;
  @ManyToOne(() => Exam, { onDelete: 'CASCADE' }) examen!: Exam;
  @Column({ type: 'varchar', length: 12 }) role!: 'radiologue' | 'ia';
  @ManyToOne(() => User, { nullable: true, onDelete: 'SET NULL', eager: true }) auteur?: User | null;
  @Column({ type: 'text' }) contenu!: string;
  @Column({ type: 'jsonb', nullable: true }) coupes?: CoupeMontree[] | null;
  @CreateDateColumn({ type: 'timestamptz' }) creeLe!: Date;
}
