import { Injectable, Logger, ServiceUnavailableException } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { promises as fs } from 'fs';
import type { CoupeMontree, RepereIA } from '../entities';

export interface ResultatIA {
  rapport: string;
  nb_images: number;
  detections: unknown[];
  modele: string;
  /** Lecture coupe par coupe + JSON du modèle */
  sortie_modele?: string;
  coupes_analysees?: number[];
  reperes?: RepereIA[];
  /** Coupes telles que l'IA les a lues, JPEG en base64 */
  coupes_images?: { coupe: number; nom: string; jpeg: string }[];
}

export interface DemandeChat {
  question: string;
  contexte: Record<string, unknown>;
  coupes: { coupe: number; jpeg: string }[];
  historique: { role: 'user' | 'assistant'; contenu: string }[];
}

export interface ReponseChat { reponse: string; coupes: CoupeMontree[] }

/**
 * Client du service d'inférence (Colab aujourd'hui, serveur GPU demain).
 * Seule AI_SERVICE_URL change entre les deux.
 */
@Injectable()
export class AiService {
  private readonly logger = new Logger('IA');
  constructor(private readonly config: ConfigService) {}

  private url(): string {
    const u = (this.config.get<string>('AI_SERVICE_URL') || '').replace(/\/+$/, '');
    if (!u) throw new ServiceUnavailableException('Service IA non configuré (AI_SERVICE_URL)');
    return u;
  }

  async etat(): Promise<{ disponible: boolean; details?: unknown }> {
    try {
      const r = await fetch(`${this.url()}/health`, { signal: AbortSignal.timeout(8000) });
      return { disponible: r.ok, details: r.ok ? await r.json() : undefined };
    } catch {
      return { disponible: false };
    }
  }

  /** Démarre le moteur IA à l'avance (machine à la demande) ; un échec est sans conséquence. */
  async prechauffer(): Promise<void> {
    try {
      await fetch(`${this.url()}/warmup`, {
        method: 'POST',
        headers: { 'X-API-Key': this.config.get<string>('AI_API_KEY', '') },
        signal: AbortSignal.timeout(10_000),
      });
    } catch { /* Colab ou serveur sans /warmup : l'analyse démarrera simplement à froid */ }
  }

  async analyser(
    fichiers: { chemin: string; nom: string; mime: string }[],
    meta: {
      region: string; patientLabel: string; indication?: string | null; question?: string | null;
      modalite?: string; patientInfo?: string;
    },
    /** Permet d'interrompre l'attente quand le radiologue arrête l'analyse. */
    annulation?: AbortSignal,
  ): Promise<ResultatIA> {
    const form = new FormData();
    for (const f of fichiers) {
      const data = await fs.readFile(f.chemin);
      form.append('files', new Blob([data], { type: f.mime }), f.nom);
    }
    form.append('region', meta.region);
    form.append('patient_label', meta.patientLabel);
    form.append('indication', meta.indication || '');
    form.append('question', meta.question || '');
    form.append('modalite', meta.modalite || '');
    form.append('patient_info', meta.patientInfo || '');

    const minutes = Number(this.config.get('AI_TIMEOUT_MIN', '10'));
    const signal = annulation
      ? AbortSignal.any([AbortSignal.timeout(minutes * 60_000), annulation])
      : AbortSignal.timeout(minutes * 60_000);
    const headers = { 'X-API-Key': this.config.get<string>('AI_API_KEY', '') };
    const appel = async (chemin: string, init: RequestInit = {}) => {
      try {
        return await fetch(`${this.url()}${chemin}`, { ...init, headers, signal });
      } catch (e) {
        if (annulation?.aborted) throw e;
        this.logger.warn(`Service IA injoignable : ${(e as Error).message}`);
        throw new ServiceUnavailableException(
          'Service IA injoignable. Vérifiez que le notebook Colab tourne et que AI_SERVICE_URL est à jour.',
        );
      }
    };
    const refus = async (r: Response) => {
      let detail = `${r.status}`;
      try { detail = ((await r.json()) as { detail?: string }).detail || detail; } catch { /* corps non JSON */ }
      return new ServiceUnavailableException(`Le service IA a refusé l'analyse : ${detail}`);
    };

    // Tâche de fond : le tunnel Cloudflare de Colab coupe toute requête au-delà de 100 s
    let r = await appel('/analyze/tache', { method: 'POST', body: form });
    if (r.status === 404 || r.status === 405) {
      // ancien serveur ou passerelle Modal : analyse en une seule requête
      r = await appel('/analyze', { method: 'POST', body: form });
      if (!r.ok) throw await refus(r);
      return (await r.json()) as ResultatIA;
    }
    if (!r.ok) throw await refus(r);
    const { tache } = (await r.json()) as { tache: string };
    for (;;) {
      await new Promise((ok) => setTimeout(ok, 5000));
      signal.throwIfAborted();
      const s = await appel(`/tache/${tache}`);
      if (!s.ok) throw await refus(s);
      const etat = (await s.json()) as { etat: string; resultat?: ResultatIA; detail?: string };
      if (etat.etat === 'termine') return etat.resultat as ResultatIA;
      if (etat.etat === 'erreur') throw new ServiceUnavailableException(`Le service IA a échoué : ${etat.detail}`);
    }
  }

  /** Question du radiologue à l'IA sur le compte rendu proposé (réponse en une requête, ~10 à 60 s). */
  async discuter(demande: DemandeChat): Promise<ReponseChat> {
    let r: Response;
    try {
      r = await fetch(`${this.url()}/chat`, {
        method: 'POST',
        headers: { 'X-API-Key': this.config.get<string>('AI_API_KEY', ''), 'Content-Type': 'application/json' },
        body: JSON.stringify(demande),
        signal: AbortSignal.timeout(3 * 60_000),
      });
    } catch (e) {
      this.logger.warn(`Service IA injoignable (discussion) : ${(e as Error).message}`);
      throw new ServiceUnavailableException('Service IA injoignable : impossible d’interroger l’IA pour le moment.');
    }
    if (r.status === 404) {
      throw new ServiceUnavailableException('Le service IA en place ne gère pas encore la discussion : redéployez-le.');
    }
    if (!r.ok) {
      let detail = `${r.status}`;
      try { detail = ((await r.json()) as { detail?: string }).detail || detail; } catch { /* corps non JSON */ }
      throw new ServiceUnavailableException(`L’IA n’a pas pu répondre : ${detail}`);
    }
    return (await r.json()) as ReponseChat;
  }
}
