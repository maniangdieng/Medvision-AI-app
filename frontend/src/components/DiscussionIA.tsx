'use client';
import { useEffect, useRef, useState } from 'react';
import { Boites } from '@/components/Boites';
import { Icone } from '@/components/Icone';
import { Alerte, Spinner } from '@/components/ui';
import { api } from '@/lib/api';
import { dateHeure } from '@/lib/format';
import type { CoupeMontree, MessageIA } from '@/lib/types';

const SUGGESTIONS = [
  'Où as-tu détecté l’anomalie ?',
  'Comment as-tu procédé pour arriver à cette conclusion ?',
  'Montre-moi la coupe la plus significative.',
  'Quels diagnostics as-tu écartés, et pourquoi ?',
];

/**
 * Discussion du radiologue avec l'IA, après le compte rendu proposé : il demande où l'anomalie a été vue,
 * comment l'IA a raisonné, et peut afficher sur le négatoscope chaque coupe citée, zone encadrée.
 */
export function DiscussionIA({ examId, ouverte, onMontrer }: {
  examId: string;
  /** false une fois le compte rendu validé : l'historique reste lisible, plus de nouvelle question */
  ouverte: boolean;
  onMontrer: (c: CoupeMontree) => void;
}) {
  const [messages, setMessages] = useState<MessageIA[] | null>(null);
  const [question, setQuestion] = useState('');
  const [enAttente, setEnAttente] = useState<string | null>(null);
  const [erreur, setErreur] = useState('');
  const fil = useRef<HTMLDivElement>(null);

  useEffect(() => {
    api<MessageIA[]>(`/exams/${examId}/chat`).then(setMessages).catch((x) => { setMessages([]); setErreur(x.message); });
  }, [examId]);

  // Le fil défile jusqu'au dernier message (sans faire défiler toute la page)
  useEffect(() => {
    const f = fil.current;
    if (f) f.scrollTo({ top: f.scrollHeight, behavior: 'smooth' });
  }, [messages, enAttente]);

  async function envoyer(texte: string) {
    const q = texte.trim();
    if (q.length < 2 || enAttente) return;
    setEnAttente(q); setQuestion(''); setErreur('');
    try {
      const m = await api<MessageIA[]>(`/exams/${examId}/chat`, { method: 'POST', json: { question: q } });
      setMessages(m);
      // la première coupe citée s'affiche d'elle-même sur le négatoscope
      const derniere = m[m.length - 1];
      if (derniere?.role === 'ia' && derniere.coupes?.length) onMontrer(derniere.coupes[0]);
    } catch (x) {
      setErreur((x as Error).message);
      setQuestion(q); // la question n'est pas perdue
    } finally {
      setEnAttente(null);
    }
  }

  const vide = messages !== null && messages.length === 0 && !enAttente;

  return (
    <section className="panneau discussion" aria-label="Discussion avec l’IA">
      <div className="panneau-titre">
        <h2><Icone nom="etincelle" />Questions à l’IA</h2>
        <span className="aide">Vérifiez où et comment l’anomalie a été détectée</span>
      </div>

      <div className="discussion-fil" ref={fil} aria-live="polite">
        {messages === null && <div className="discussion-centre"><Spinner label="Chargement de la discussion" /></div>}
        {vide && (
          <p className="discussion-intro">
            {ouverte
              ? 'Demandez à l’IA de justifier son compte rendu. Elle répond en s’appuyant sur les coupes qu’elle a lues, et encadre sur l’image la zone dont elle parle.'
              : 'Aucune question n’a été posée à l’IA pour cet examen.'}
          </p>
        )}
        {messages?.map((m) => (
          <div key={m.id} className={`bulle bulle-${m.role}`}>
            <div className="bulle-texte">{m.contenu}</div>
            {m.role === 'ia' && !!m.coupes?.length && (
              <div className="bulle-coupes">
                {m.coupes.map((c, i) => (
                  <button key={i} className="coupe-citee" onClick={() => onMontrer(c)} title="Afficher sur le négatoscope">
                    <span className="coupe-citee-image">
                      <img src={`/api/exams/${examId}/coupes/${c.coupe}`} alt="" loading="lazy" />
                      <Boites boites={c.boites.map((b) => ({ ...b, genre: 'reponse' }))} etiquettes={false} />
                    </span>
                    <span className="coupe-citee-texte">
                      <strong>Coupe {c.coupe}</strong>
                      {c.legende && <span>{c.legende}</span>}
                    </span>
                  </button>
                ))}
              </div>
            )}
            <div className="bulle-meta">
              {m.role === 'ia' ? 'IA' : m.auteur ? `Dr ${m.auteur.prenom} ${m.auteur.nom}` : 'Radiologue'} · {dateHeure(m.creeLe)}
            </div>
          </div>
        ))}
        {enAttente && (
          <>
            <div className="bulle bulle-radiologue"><div className="bulle-texte">{enAttente}</div></div>
            <div className="bulle bulle-ia bulle-attente">
              <Spinner taille={14} /> L’IA réexamine les coupes…
            </div>
          </>
        )}
      </div>

      {erreur && <div className="discussion-erreur"><Alerte genre="erreur">{erreur}</Alerte></div>}

      {ouverte ? (
        <div className="discussion-saisie">
          {vide && (
            <div className="suggestions">
              {SUGGESTIONS.map((s) => <button key={s} className="suggestion" onClick={() => envoyer(s)}>{s}</button>)}
            </div>
          )}
          <form onSubmit={(x) => { x.preventDefault(); envoyer(question); }} className="discussion-formulaire">
            <textarea
              value={question}
              onChange={(x) => setQuestion(x.target.value)}
              onKeyDown={(x) => {
                if (x.key === 'Enter' && !x.shiftKey) { x.preventDefault(); envoyer(question); }
              }}
              placeholder="Ex. : sur quelle coupe vois-tu la lésion ? Montre-moi la coupe 12."
              aria-label="Question à l’IA"
              maxLength={2000}
              rows={2}
              disabled={!!enAttente}
            />
            <button className="btn btn-principal btn-icone" type="submit" disabled={!!enAttente || question.trim().length < 2} aria-label="Envoyer la question">
              {enAttente ? <Spinner taille={16} /> : <Icone nom="avion" />}
            </button>
          </form>
          <p className="aide">Entrée pour envoyer · Maj+Entrée pour aller à la ligne. Les zones encadrées sont approximatives : c’est à vous de confirmer sur l’image.</p>
        </div>
      ) : (
        <p className="aide discussion-close">Compte rendu validé : la discussion est close.</p>
      )}
    </section>
  );
}
