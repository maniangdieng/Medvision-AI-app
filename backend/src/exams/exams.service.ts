import {
  BadRequestException, ForbiddenException, Injectable, Logger, NotFoundException, OnApplicationBootstrap,
} from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { InjectRepository } from '@nestjs/typeorm';
import { promises as fs } from 'fs';
import * as path from 'path';
import { In, Repository } from 'typeorm';
import { AiService, ResultatIA } from '../ai/ai.service';
import { AuditService } from '../audit/audit.service';
import { ChatMessage, Exam, ExamImage, ExamStatus, Report, Role, User } from '../entities';

export function dossierUploads(): string {
  return path.resolve(process.env.UPLOAD_DIR || './uploads');
}

/** Coupes telles que l'IA les a lues : uploads/coupes/<examen>/<numéro>.jpg */
export function dossierCoupes(examId: string): string {
  return path.join(dossierUploads(), 'coupes', examId);
}

/** Numéros de coupe cités dans un texte : « coupe 12 », « coupes 3, 5 et 7 », « images 4 à 6 ». */
export function coupesCitees(texte: string): number[] {
  const out = new Set<number>();
  const motif = /(?:coupes?|images?|slices?)\s*(?:n°\s*)?(\d+(?:\s*(?:,|et|à|-)\s*\d+)*)/gi;
  for (const m of texte.matchAll(motif)) {
    const nombres = m[1].match(/\d+/g)!.map(Number);
    if (/\d+\s*(?:à|-)\s*\d+/.test(m[1]) && nombres.length === 2 && nombres[1] - nombres[0] <= 10) {
      for (let n = nombres[0]; n <= nombres[1]; n++) out.add(n); // intervalle court : toutes les coupes
    } else nombres.forEach((n) => out.add(n));
  }
  return [...out];
}

const MAX_COUPES_CHAT = 20;

@Injectable()
export class ExamsService implements OnApplicationBootstrap {
  private readonly logger = new Logger('Examens');
  /** File d'attente : le GPU Colab ne traite qu'un dossier à la fois. */
  private file: Promise<void> = Promise.resolve();
  /** Analyse envoyée au service IA en ce moment, avec de quoi interrompre la requête. */
  private enCours: { id: string; ctrl: AbortController } | null = null;
  /** Analyses arrêtées pendant qu'elles attendaient leur tour dans la file. */
  private readonly annulees = new Set<string>();

  constructor(
    @InjectRepository(Exam) private readonly exams: Repository<Exam>,
    @InjectRepository(ExamImage) private readonly images: Repository<ExamImage>,
    @InjectRepository(Report) private readonly reports: Repository<Report>,
    @InjectRepository(ChatMessage) private readonly messages: Repository<ChatMessage>,
    private readonly ai: AiService,
    private readonly audit: AuditService,
    readonly config: ConfigService,
  ) {}

  async trouver(id: string, user: User): Promise<Exam> {
    const e = await this.exams.findOne({
      where: { id },
      relations: { patient: true, images: true, rapport: true, demandePar: true, envoyePar: true },
    });
    if (!e) throw new NotFoundException('Examen introuvable');
    if (user.role === Role.MEDECIN) {
      // un médecin ne consulte que les examens qu'il a prescrits, et le rapport seulement une fois validé
      if (e.demandePar?.id !== user.id) throw new NotFoundException('Examen introuvable');
      if (e.statut !== ExamStatus.VALIDE) e.rapport = null;
      if (e.rapport) e.rapport.reperes = null; // repères = outil de vérification du radiologue
    }
    return e;
  }

  /**
   * La file vit en mémoire : après un redémarrage du serveur, les analyses qui y étaient n'aboutiront jamais.
   * On les passe en échec pour qu'elles puissent être relancées, au lieu de rester « en cours » indéfiniment.
   */
  async onApplicationBootstrap(): Promise<void> {
    const r = await this.exams.update(
      { statut: In([ExamStatus.EN_ATTENTE, ExamStatus.ANALYSE_EN_COURS]) },
      { statut: ExamStatus.ECHEC, erreur: 'Analyse interrompue par un redémarrage du serveur. Relancez-la.' },
    );
    if (r.affected) this.logger.warn(`${r.affected} analyse(s) interrompue(s) par le redémarrage, passée(s) en échec`);
  }

  /** Met l'analyse en file et rend la main immédiatement. */
  planifierAnalyse(examId: string, user: User): void {
    this.annulees.delete(examId);
    this.file = this.file.then(() => this.analyser(examId, user)).catch(() => undefined);
  }

  private infoPatient(p: Exam['patient']): string {
    const age = p.dateNaissance ? `${Math.floor((Date.now() - new Date(p.dateNaissance).getTime()) / 31_557_600_000)} ans` : '';
    const sexe = p.sexe === 'M' ? 'masculin' : p.sexe === 'F' ? 'féminin' : '';
    return [age, sexe].filter(Boolean).join(', ');
  }

  /** Arrête une analyse en cours ou en attente ; l'examen passe en échec et peut être relancé. */
  async annulerAnalyse(examId: string, user: User): Promise<void> {
    const exam = await this.exams.findOneBy({ id: examId });
    if (!exam) throw new NotFoundException('Examen introuvable');
    if (![ExamStatus.EN_ATTENTE, ExamStatus.ANALYSE_EN_COURS].includes(exam.statut)) {
      throw new BadRequestException('Aucune analyse en cours pour cet examen');
    }
    if (this.enCours?.id === examId) this.enCours.ctrl.abort();
    else this.annulees.add(examId); // en attente dans la file, ou orpheline : ne sera pas lancée
    await this.exams.update(examId, { statut: ExamStatus.ECHEC, erreur: `Analyse arrêtée par Dr ${user.prenom} ${user.nom}.` });
  }

  private async analyser(examId: string, user: User): Promise<void> {
    if (this.annulees.delete(examId)) return;
    const exam = await this.exams.findOne({ where: { id: examId }, relations: { patient: true, rapport: true } });
    if (!exam || exam.statut === ExamStatus.VALIDE) return;
    const imgs = await this.images.createQueryBuilder('i').addSelect('i.cheminStockage')
      .where('i.examenId = :id', { id: examId }).getMany();

    await this.exams.update(examId, { statut: ExamStatus.ANALYSE_EN_COURS, erreur: null });
    const debut = Date.now();
    const ctrl = new AbortController();
    this.enCours = { id: examId, ctrl };
    try {
      const res = await this.ai.analyser(
        imgs.map((i) => ({ chemin: path.join(dossierUploads(), i.cheminStockage), nom: i.nomOriginal, mime: i.typeMime })),
        {
          region: exam.region,
          // le nom du patient ne quitte pas l'hôpital : seul le numéro de dossier est envoyé au service IA
          patientLabel: exam.patient.numeroDossier,
          indication: exam.indication,
          question: exam.question,
          modalite: exam.modalite,
          // âge et sexe seulement (pas d'identité) : ils orientent la lecture des images
          patientInfo: this.infoPatient(exam.patient),
        },
        ctrl.signal,
      );
      const coupes = await this.enregistrerCoupes(examId, res);
      const donnees = {
        texteIA: res.rapport,
        texteFinal: res.rapport,
        detectionsInternes: res.detections,
        nbImagesAnalysees: res.nb_images,
        modele: res.modele,
        coupes,
        reperes: (res.reperes ?? []).filter((r) => coupes?.some((c) => c.coupe === r.coupe)),
        lectureIA: res.sortie_modele ?? null,
      };
      // nouveau compte rendu : l'ancienne discussion portait sur un autre texte
      await this.messages.delete({ examen: { id: examId } });
      if (exam.rapport) await this.reports.update(exam.rapport.id, donnees);
      else await this.reports.insert({ ...donnees, examen: { id: examId } });
      await this.exams.update(examId, { statut: ExamStatus.A_VALIDER });
      await this.audit.log('ANALYSE_IA_OK', { user, entite: 'examen', entiteId: examId,
        details: `${res.nb_images} images, ${Math.round((Date.now() - debut) / 1000)} s` });
    } catch (e) {
      if (ctrl.signal.aborted) return; // arrêtée à la demande : annulerAnalyse a déjà mis l'examen à jour
      const msg = (e as Error).message;
      this.logger.warn(`Analyse ${examId} échouée : ${msg}`);
      await this.exams.update(examId, { statut: ExamStatus.ECHEC, erreur: msg.slice(0, 500) });
      await this.audit.log('ANALYSE_IA_ECHEC', { user, entite: 'examen', entiteId: examId, details: msg });
    } finally {
      if (this.enCours?.ctrl === ctrl) this.enCours = null;
    }
  }

  /** Écrit les coupes lues par l'IA (remplace celles d'une analyse précédente). */
  private async enregistrerCoupes(examId: string, res: ResultatIA): Promise<Report['coupes']> {
    if (!res.coupes_images?.length) return null; // ancien service IA : pas de coupes renvoyées
    const dossier = dossierCoupes(examId);
    await fs.rm(dossier, { recursive: true, force: true });
    await fs.mkdir(dossier, { recursive: true });
    const out: { coupe: number; nom: string }[] = [];
    for (const c of res.coupes_images) {
      const n = Math.trunc(Number(c.coupe));
      if (!Number.isFinite(n) || n < 1) continue;
      await fs.writeFile(path.join(dossier, `${n}.jpg`), Buffer.from(c.jpeg, 'base64'));
      out.push({ coupe: n, nom: path.basename(String(c.nom || '')).slice(0, 200) });
    }
    return out;
  }

  /** Chemin d'une coupe analysée, après contrôle d'accès à l'examen. */
  async cheminCoupe(examId: string, coupe: number, user: User): Promise<string> {
    const e = await this.trouver(examId, user);
    if (!e.rapport?.coupes?.some((c) => c.coupe === coupe)) throw new NotFoundException('Coupe inconnue');
    return path.join(dossierCoupes(examId), `${coupe}.jpg`);
  }

  async discussion(examId: string, user: User): Promise<ChatMessage[]> {
    await this.trouver(examId, user);
    return this.messages.find({ where: { examen: { id: examId } }, order: { creeLe: 'ASC' } });
  }

  /** Pose une question à l'IA sur le compte rendu proposé ; enregistre la question et la réponse. */
  async questionner(examId: string, question: string, user: User): Promise<ChatMessage[]> {
    const exam = await this.trouver(examId, user);
    if (!exam.rapport) throw new BadRequestException('Aucun compte rendu : lancez d’abord l’analyse');
    if (exam.statut !== ExamStatus.A_VALIDER) {
      throw new BadRequestException('La discussion avec l’IA n’est ouverte que tant que le compte rendu est à valider');
    }
    const rapport = await this.reports.createQueryBuilder('r').addSelect('r.lectureIA')
      .where('r.id = :id', { id: exam.rapport.id }).getOneOrFail();
    const historique = await this.messages.find({ where: { examen: { id: examId } }, order: { creeLe: 'ASC' } });
    const disponibles = (rapport.coupes ?? []).map((c) => c.coupe);

    // Coupes jointes : celles des repères, celles déjà montrées, celles que le radiologue cite ; à défaut,
    // un échantillon réparti sur le dossier. L'ensemble change peu d'une question à l'autre (cache de l'API).
    const citees = new Set(coupesCitees(question));
    const voulues = new Set<number>([
      ...(rapport.reperes ?? []).map((r) => r.coupe),
      ...historique.flatMap((m) => [...(m.coupes ?? []).map((c) => c.coupe), ...coupesCitees(m.contenu)]),
      ...citees,
    ]);
    let choisies = disponibles.filter((n) => voulues.has(n));
    if (!choisies.length && disponibles.length) {
      const k = Math.min(8, disponibles.length);
      choisies = [...new Set(Array.from({ length: k }, (_, i) =>
        disponibles[Math.round((i * (disponibles.length - 1)) / Math.max(k - 1, 1))]))];
    }
    // au-delà de la limite, les coupes citées dans la question passent en premier
    choisies = [...choisies.filter((n) => citees.has(n)), ...choisies.filter((n) => !citees.has(n))]
      .slice(0, MAX_COUPES_CHAT).sort((a, b) => a - b);
    const coupes: { coupe: number; jpeg: string }[] = [];
    for (const n of choisies) {
      try {
        coupes.push({ coupe: n, jpeg: (await fs.readFile(path.join(dossierCoupes(examId), `${n}.jpg`))).toString('base64') });
      } catch { /* fichier absent (volume réinitialisé) : la coupe n'est pas jointe */ }
    }

    const reponse = await this.ai.discuter({
      question,
      contexte: {
        region: exam.region, modalite: exam.modalite, indication: exam.indication, question: exam.question,
        lecture: rapport.lectureIA, rapport: rapport.texteFinal, reperes: rapport.reperes ?? [],
        coupes_analysees: disponibles,
      },
      coupes,
      historique: historique.map((m) => ({
        role: m.role === 'ia' ? 'assistant' as const : 'user' as const,
        contenu: m.role === 'ia' && m.coupes?.length
          ? `${m.contenu}\n(Coupes montrées : ${m.coupes.map((c) => c.coupe).join(', ')})`
          : m.contenu,
      })),
    });
    // question et réponse enregistrées ensemble, une fois la réponse obtenue : pas de question orpheline
    await this.messages.save(this.messages.create({
      examen: { id: examId }, role: 'radiologue', auteur: { id: user.id } as User, contenu: question,
    }));
    await this.messages.save(this.messages.create({
      examen: { id: examId }, role: 'ia', contenu: reponse.reponse, coupes: reponse.coupes ?? [],
    }));
    return this.discussion(examId, user);
  }

  async cheminImage(examId: string, imageId: string): Promise<ExamImage> {
    const img = await this.images.createQueryBuilder('i').addSelect('i.cheminStockage')
      .where('i.id = :imageId AND i.examenId = :examId', { imageId, examId }).getOne();
    if (!img || !img.apercu) throw new NotFoundException();
    return img;
  }

  async modifierRapport(examId: string, texte: string, user: User): Promise<Report> {
    const exam = await this.trouver(examId, user);
    if (!exam.rapport) throw new NotFoundException('Aucun rapport pour cet examen');
    if (exam.statut === ExamStatus.VALIDE) throw new ForbiddenException('Rapport déjà validé : il ne peut plus être modifié');
    await this.reports.update(exam.rapport.id, { texteFinal: texte });
    return this.reports.findOneByOrFail({ id: exam.rapport.id });
  }

  async validerRapport(examId: string, user: User): Promise<Exam> {
    const exam = await this.trouver(examId, user);
    if (!exam.rapport) throw new BadRequestException('Aucun rapport à valider');
    if (exam.statut !== ExamStatus.A_VALIDER) throw new BadRequestException('Cet examen n\'est pas en attente de validation');
    await this.reports.update(exam.rapport.id, { validePar: { id: user.id } as User, valideLe: new Date() });
    await this.exams.update(examId, { statut: ExamStatus.VALIDE });
    return this.trouver(examId, user);
  }

  async supprimerFichiers(noms: string[]): Promise<void> {
    await Promise.all(noms.map((n) => fs.unlink(path.join(dossierUploads(), n)).catch(() => undefined)));
  }
}
